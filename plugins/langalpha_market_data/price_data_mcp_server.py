#!/usr/bin/env python3
"""Price Data MCP Server.

Provides normalized OHLCV time series data and short sale analytics via MCP.

Design goals:
- Small, stable tool surface (high PTC value)
- Standard agent-facing envelope (see mcp_servers/AGENT_CONTRACT.md)
- Can run in sandbox (stdio) for OSS/dev
- Can be deployed externally (http/sse) for production

Tools:
- get_stock_data: stock OHLCV
- get_asset_data: stock/commodity/crypto/forex OHLCV
- get_short_data: short interest (bi-monthly) and short volume (daily)

Symbols are resolved at the boundary through market_protocol (canonical
identity, currency, timezone); prices are returned in major currency units
(GBX/pence venues converted to pounds).
"""

# NOTE: Tool docstrings in this file are hand-tuned agent prompt surface (parsed
# into agent prompts and generated sandbox wrappers) and are content-pinned by
# tests/unit/mcp_servers/test_agent_contract.py. Read mcp_servers/AGENT_CONTRACT.md
# before editing; intentional changes must regenerate agent_docstring_lock.json.

from __future__ import annotations

try:
    from _bootstrap import MCPServer  # script launch: mcp_servers/ is sys.path[0]
except ModuleNotFoundError:  # imported as a package module (tests)
    from mcp_servers._bootstrap import MCPServer

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone as _tz
from typing import Any, Literal, Optional

import httpx

from data_client.fmp import close_fmp_client, get_fmp_client
from data_client.lifespan import closing_lifespan
from data_client.langalpha_data import (
    DAILY_INTERVALS,
    close_langalpha_data_mcp_client,
    get_langalpha_data_mcp_client,
)
from data_client.market_data_provider import symbol_market
from data_client.normalize import (  # DALTON-HOOK(market-data-fallback)
    listing_currency,
    minor_unit_places,
    normalize_bars,
    populated,
    restamp_daily_index,
    scale_price,
    series_labels,
    symbol_timezone,
)
<<<<<<< HEAD
from data_client.ginlix_data.cn_source import GinlixDataCnSource
from data_client.ginlix_data.directory import NameDirectory
from market_protocol import (  # DALTON-HOOK(stock-move-upgrade)
=======
from data_client.langalpha_data.cn_source import LangAlphaDataCnSource
from data_client.langalpha_data.directory import NameDirectory
from market_protocol import (
>>>>>>> upstream/main
    InstrumentRef,
    index_families,
    is_family_index,
    market_of,
    to_canonical,
    to_legacy_api,
    to_request_spelling,
)
from market_protocol.enums import AssetClass
from market_protocol.symbology import FUTURES_MIC

try:
    from _envelope import (
        error_from_exception,
        error_from_upstream,
        make_error,
        make_response,
        normalize_interval,
    )
    from _yf_common import boundary as _yf_boundary  # DALTON-HOOK(market-data-fallback)
except ModuleNotFoundError:  # imported as a package module (tests)
    from mcp_servers._envelope import (
        error_from_exception,
        error_from_upstream,
        make_error,
        make_response,
        normalize_interval,
    )
    from mcp_servers._yf_common import boundary as _yf_boundary  # DALTON-HOOK(market-data-fallback)

from mcp_servers._dates import (
    FROM_TO,
    NEW_YORK,
    Bounds,
    DateBoundError,
    commodity_daily_days,
    daily_days,
    intraday_window,
    whole_daily_days,
)
from mcp_servers._schemas import (
    BAR_LABELS,
    FALLBACK_FROM,
    INCOMPLETE,
    OBJECT,
    RECORDS,
    RECORDS_BY_KEY,
    STR,
    TRUNCATED,
    described,
    envelope_schema,
    output_model,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Clients
# ---------------------------------------------------------------------------


_langalpha_data = get_langalpha_data_mcp_client()

<<<<<<< HEAD
# Intervals served by each family. Stock/index route through the ginlix-data
# (CN daily, US) + yfinance + FMP (global) fetch clients, which cover intraday
# + daily only.
# DALTON-HOOK(market-data-fallback): yfinance sits ahead of FMP (Dalton's
# market_data.providers order; see the _yf import block).
=======
# Intervals served by each family. Stock/index route through the LangAlpha Data
# (CN daily, US) + FMP (global) fetch clients, which cover intraday + daily only.
>>>>>>> upstream/main
_STOCK_INTRADAY = {"1min", "5min", "15min", "30min", "1hour", "4hour"}
_STOCK_INTERVALS = _STOCK_INTRADAY | {"1day"}
# FMP commodity/crypto/forex intraday coverage is narrower.
_ASSET_INTRADAY = {"1min", "5min", "1hour"}
_ASSET_INTERVALS = _ASSET_INTRADAY | {"1day"}

#: Calendar days of daily bars an undated CN request gets. The CN source would
#: fill two years, the window its live cache entry covers; an agent's undated
#: question is about the recent tape, and FMP's own undated window keeps the
#: other listings about as short.
_CN_DEFAULT_DAILY_DAYS = 90

#: Family indexes the US tier serves: the known families homed on a US venue.
_US_INDEX_FAMILIES = frozenset(
    ref.index_family for ref in index_families() if market_of(ref) == "us"
)


_lifespan = closing_lifespan(close_langalpha_data_mcp_client, close_fmp_client)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


_Resolved = tuple[str, str, Optional[str], Optional[str], Optional[InstrumentRef]]


def _resolve(symbol: str, asset_class: Optional[AssetClass] = None) -> _Resolved:
    """Resolve a caller symbol via the protocol registry.

    Returns ``(display, legacy, currency, timezone, ref)``: the spelling the
    tool answers with, the legacy provider spelling, ISO-4217 price currency,
    IANA timezone, and the ref itself. Falls back to the raw symbol with unknown
    currency/tz and no ref. A family index answers as ``^GSPC``, never its
    family name: a bare ``SPX`` sent back would read as a stock listing.
    """
    try:
        ref = to_canonical(symbol, asset_class=asset_class)
        return to_request_spelling(ref), to_legacy_api(ref), listing_currency(ref), ref.tz, ref
    except Exception:  # noqa: BLE001
        return symbol, symbol, None, None, None


def _resolve_interval(
    interval: str, served: set[str], *, symbol: str
) -> tuple[Optional[str], Optional[dict]]:
    """Normalize *interval* to canonical vocab, constrained to *served*.

    Returns ``(canonical, None)`` on success or ``(None, error_envelope)`` for
    unknown spellings and vocab this tool does not serve.
    """
    canonical = normalize_interval(interval)
    if canonical is None or canonical not in served:
        return None, make_error(
            "unsupported_interval",
            f"Interval {interval!r} is not supported by this tool.",
            symbol=symbol,
            interval=interval,
            supported=sorted(served),
        )
    return canonical, None


def _display_rows(
    rows: list[dict], symbol: str, *, intraday: bool, places: int = 0
) -> list[dict]:
    """Raw provider rows → ascending ``{date, open, high, low, close, volume}``.

    Timestamps are localized to *symbol*'s exchange timezone; price fields are
    shifted to major units (``places`` = 2 for GBX/pence venues). Volume is a
    share count and never scaled.
    """
    normalized = normalize_bars(rows, symbol, intraday=intraday)  # descending
    normalized.reverse()  # ascending, oldest-first (contract)
    if places:
        for row in normalized:
            for field in ("open", "high", "low", "close"):
                row[field] = scale_price(row[field], places)
    return normalized


def _series_labels(env: dict, ref: Optional[InstrumentRef], interval: str) -> dict:
    """:func:`series_labels` for an ascending envelope."""
    newest = env["data"][-1]["date"] if env["data"] else None
    return series_labels(env["source"], ref, interval, newest)


_names = NameDirectory(_langalpha_data.get_instruments_v2, deadline=2.0)
_cn = LangAlphaDataCnSource(_langalpha_data)


def _http_miss(exc: httpx.HTTPError) -> str:
    """The error class, and the status when there was one; never the URL."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{type(exc).__name__} {exc.response.status_code}"
    return type(exc).__name__


# DALTON-HOOK(market-data-fallback): Dalton's provider order (config.dalton.yaml
# market_data.providers) answers free yfinance ahead of FMP wherever both can
# serve, so FMP's ~250 calls/day free quota survives for what only FMP has. The
# sandbox ships MCP server processes neither config.yaml nor the config loader
# (only data_client + market_protocol, see _SANDBOX_INTERNAL_PACKAGES), and
# mcp.json passes no APP_ENV, so the order cannot be read from the deployed
# overlay — it is pinned here to match it.
try:
    import yfinance as _yf
except ImportError:  # an image without yfinance keeps the FMP chain
    _yf = None  # type: ignore[assignment]

_YF_INTERVALS: dict[str, str] = {
    "1min": "1m",
    "5min": "5m",
    "15min": "15m",
    "30min": "30m",
    "1hour": "1h",
    "1day": "1d",
}
#: Calendar days of history an undated request gets, keyed by yfinance
#: interval — inside Yahoo's caps (1m: 8d, sub-hour: 60d, 1h: 730d) and as
#: deep as the daily default the rest of the chain serves.
_YF_LOOKBACK_DAYS: dict[str, int] = {"1m": 6, "5m": 57, "15m": 57, "30m": 57, "1h": 727, "1d": 730}


def _yf_exclusive_end(end: str) -> str:
    """Advance an inclusive end date to yfinance's exclusive ``end`` bound."""
    try:
        return ((datetime.strptime(end.strip()[:10], "%Y-%m-%d") + timedelta(days=1)).date()).isoformat()
    except ValueError:
        return end


# DALTON-HOOK(market-data-fallback): interpret intraday start/end strings with
# HH:MM[:SS] in the instrument's exchange timezone and filter returned bars to
# the requested window.
def _yf_parse_exchange_bound_ms(
    bound: Optional[str], display: str, *, is_end: bool
) -> Optional[int]:
    if not bound:
        return None
    s = bound.strip().replace("T", " ")
    if not s:
        return None
    tz = symbol_timezone(display)
    dt: Optional[datetime] = None
    if len(s) == 10:
        try:
            dt = datetime.strptime(s, "%Y-%m-%d")
            if is_end:
                dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999)
        except ValueError:
            return None
    else:
        for fmt, pad_end_seconds in (("%Y-%m-%d %H:%M:%S", False), ("%Y-%m-%d %H:%M", True)):
            try:
                dt = datetime.strptime(s, fmt)
                if is_end and pad_end_seconds:
                    dt = dt.replace(second=59, microsecond=999999)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    return int(dt.replace(tzinfo=tz).timestamp() * 1000)


def _filter_display_rows_to_window(
    rows: list[dict],
    start_date: Optional[str],
    end_date: Optional[str],
    *,
    intraday: bool,
) -> list[dict]:
    if not rows or (not start_date and not end_date):
        return rows
    start_bound: Optional[str] = None
    end_bound: Optional[str] = None
    if start_date:
        s = start_date.strip().replace("T", " ")
        if intraday:
            start_bound = f"{s} 00:00:00" if len(s) == 10 else (f"{s}:00" if len(s) == 16 else s[:19])
        else:
            start_bound = s[:10]
    if end_date:
        e = end_date.strip().replace("T", " ")
        if intraday:
            end_bound = f"{e} 23:59:59" if len(e) == 10 else (f"{e}:59" if len(e) == 16 else e[:19])
        else:
            end_bound = e[:10]
    return [
        r
        for r in rows
        if (not start_bound or r["date"] >= start_bound)
        and (not end_bound or r["date"] <= end_bound)
    ]


def _yf_expected_session_day(display: str, start_day: date) -> Optional[date]:
    """The session an intraday start belongs to: its own day when that trades,
    else the next session (a weekend/holiday start gets the next open)."""
    try:
        from market_protocol.calendars import get_calendar

        cal = get_calendar(to_canonical(display).calendar_id)
    except Exception:  # noqa: BLE001 — unknown venue, caller falls back to a grace span
        return None
    day = start_day
    for _ in range(15):  # enough to bridge the longest venue holiday closure
        if cal.is_trading_day(day):
            return day
        day = day + timedelta(days=1)
    return None


# DALTON-HOOK(market-data-fallback): the first bar need not carry the requested
# start itself — a weekend start gets Monday's daily bar, a 13:01 intraday
# start the 13:05 bar (or the next session's open when 13:01 sits in a break).
# Only a real gap counts as uncovered (a capped 1m history serving the last
# 7 days of a two-month request); the old timestamp comparison read every
# off-hours start as a miss and burned FMP quota re-asking a served window.
def _yf_start_deadline_ms(
    display: str, start_date: str, interval: str, *, extended_hours: bool = False
) -> Optional[int]:
    """The latest first bar that still covers an intraday *start_date*.

    The start itself anchors it when it sits inside trading hours; otherwise
    the next session open does — the reopen when the start sits inside a
    venue's midday break, that session's open when it is earlier, the next
    session's open when it is past the close or on a non-trading day. One bar
    interval of slack rides on top (the 13:05 bar covers a 13:01 5min start).
    With *extended_hours* the session widens to the venue's pre-market open
    and after-hours close where it has them, so a start inside those hours
    anchors to itself — a 17:00 start on a 16:00-close venue is covered by a
    17:05 after-hours bar, not handed to the next day's open.
    """
    start_ms = _yf_parse_exchange_bound_ms(start_date, display, is_end=False)
    if start_ms is None:
        return None
    try:
        from market_protocol.calendars import get_calendar, session_bounds

        ref = to_canonical(display)
        cal = get_calendar(ref.calendar_id)
    except Exception:  # noqa: BLE001 — no calendar: caller keeps day granularity
        return None
    # Only XcalsCalendar carries extended bounds; hand-rolled regimes (and a
    # False flag) keep the regular session, which for them is the whole day.
    extended_bounds = (
        getattr(cal, "extended_bounds_ms", None) if extended_hours else None
    )
    day = datetime.fromtimestamp(start_ms / 1000, cal.tz).date()
    for _ in range(15):  # enough to bridge the longest venue holiday closure
        if cal.is_trading_day(day):
            bounds = session_bounds(ref.calendar_id, day.isoformat())
            if bounds and bounds[0] is not None:
                open_ms, close_ms, brk_start, brk_end = bounds
                if extended_bounds is not None:
                    # DALTON-HOOK(market-data-fallback): the fetch asked for
                    # pre/post bars, so coverage runs on the extended data day;
                    # judged against the regular close, a start in after-hours
                    # would look answered by the next session's open even when
                    # the symbol printed nothing until then. None means this
                    # venue has no extended hours: outside the regular session
                    # it is simply closed, regular bounds decide.
                    ext = extended_bounds(day)
                    if ext is not None:
                        open_ms, close_ms = ext
                if start_ms <= open_ms:
                    anchor = open_ms
                elif brk_start is not None and brk_end is not None and brk_start <= start_ms < brk_end:
                    anchor = brk_end
                elif start_ms < close_ms:
                    anchor = start_ms
                else:
                    anchor = None  # past this session's close: the next session's open
                if anchor is not None:
                    return anchor + _INTRADAY_SPAN_SECONDS.get(interval, 0) * 1000
        day = day + timedelta(days=1)
    return None


def _yf_covers_start(
    rows: list[dict],
    start_date: Optional[str],
    *,
    intraday: bool,
    display: str = "",
    interval: str = "",
    extended_hours: bool = False,
) -> bool:
    if not start_date or not rows:
        return True
    s = start_date.strip().replace("T", " ")
    first_date = str(rows[0].get("date") or "").strip()
    if not first_date:
        return True
    try:
        start_day = date.fromisoformat(s[:10])
        first_day = date.fromisoformat(first_date[:10])
    except ValueError:
        return True
    if intraday:
        # DALTON-HOOK(market-data-fallback): within the start's own session
        # the bar clock matters too: a first bar at 14:00 does not cover a
        # 09:30 request even though the dates match. The deadline — the start
        # anchored to the next open when it sits off-hours (past the close,
        # a weekend, a holiday), plus one interval — subsumes the day check,
        # so it decides first; the day-level check alone cannot see that an
        # off-hours start belongs to the *next* session's first bar. Only
        # when the deadline cannot be computed (no venue calendar,
        # unparseable timestamps) does the day-granular verdict stand.
        deadline_ms = _yf_start_deadline_ms(display, s, interval, extended_hours=extended_hours)
        first_ms = _yf_parse_exchange_bound_ms(first_date, display, is_end=False)
        if deadline_ms is not None and first_ms is not None:
            return first_ms <= deadline_ms
        expected = _yf_expected_session_day(display, start_day)
        if expected is not None and first_day > expected:
            return False
    return (first_day - start_day).days <= 4


_INTRADAY_SPAN_SECONDS: dict[str, int] = {
    "1min": 60, "5min": 300, "15min": 900, "30min": 1800, "1hour": 3600,
}


def _drop_midday_break_bars(
    rows: list[dict], display: str, canonical: str
) -> list[dict]:
    """Mirror the main chain's midday-break placement (yfinance
    ``data_source._place_in_sessions``): a bar wholly inside a venue's break is
    Yahoo's zero-volume padding and is dropped; one that starts inside the
    break and ends past the reopen carries the reopen's trades and is
    re-anchored there. Venues without a break have no midday window and keep
    every bar. Built on ``market_protocol`` alone (the sandbox ships no ``src.``
    packages), so both legs of the chain drop the same bars.
    """
    try:
        from market_protocol.calendars import get_calendar, session_bounds

        ref = to_canonical(display)
        cal = get_calendar(ref.calendar_id)
    except Exception:  # noqa: BLE001 — no calendar, no break to filter
        return rows
    span_ms = _INTRADAY_SPAN_SECONDS.get(canonical, 0) * 1000
    breaks: dict[date, Optional[tuple[int, int]]] = {}
    placed: list[dict] = []
    for bar in rows:
        day = datetime.fromtimestamp(bar["time"] / 1000, cal.tz).date()
        if day not in breaks:
            bounds = session_bounds(ref.calendar_id, day.isoformat())
            breaks[day] = (bounds[2], bounds[3]) if bounds and bounds[2] is not None else None
        brk = breaks[day]
        if brk is None or not brk[0] <= bar["time"] < brk[1]:
            placed.append(bar)
        elif bar["time"] + span_ms > brk[1]:
            placed.append({**bar, "time": brk[1]})
    return placed


def _yf_fetch_history(
    display: str,
    canonical: str,
    start_date: Optional[str],
    end_date: Optional[str],
    *,
    extended_hours: bool = False,
) -> list[dict]:
    """Synchronous yfinance history → epoch-ms OHLCV rows (`normalize_bars` shape).

    Raises nothing the caller can't treat as a soft miss; an empty history
    returns ``[]`` so the chain falls through to FMP.
    """
    yf_symbol = _yf_boundary(display)[1]
    kwargs: dict[str, Any] = {
        "interval": _YF_INTERVALS[canonical],
        # Split-adjusted only, the whole chain's declared price treatment —
        # conventions never blend across a provider failover.
        "auto_adjust": False,
    }
    if extended_hours and canonical != "1day":
        kwargs["prepost"] = True
    if start_date:
        kwargs["start"] = start_date.strip()[:10]
    if end_date:
        kwargs["end"] = _yf_exclusive_end(end_date)
    if not start_date and not end_date:
        lookback = timedelta(days=_YF_LOOKBACK_DAYS.get(_YF_INTERVALS[canonical], 730))
        kwargs["start"] = (datetime.now(_tz.utc) - lookback).strftime("%Y-%m-%d")

    df = _yf.Ticker(yf_symbol).history(**kwargs)
    if df is None or df.empty:
        return []
    # A NaN-priced row (halted session, gap padding) must not propagate NaN
    # into the response — drop it here.
    df = df.copy().dropna(subset=["Open", "High", "Low", "Close"])
    if canonical == "1day":
        # DALTON-HOOK(market-data-fallback): reuse the main chain's daily
        # restamp so FX daily bars (stamped by Yahoo at London midnight) are
        # anchored at midnight in the instrument's protocol timezone (UTC).
        df.index = restamp_daily_index(df.index, symbol_timezone(display))
    rows: list[dict] = []
    for idx, row in df.iterrows():
        try:
            ts = int(idx.timestamp() * 1000)
        except (AttributeError, OSError, OverflowError, ValueError):
            continue
        volume = row["Volume"]
        rows.append(
            {
                "time": ts,
                "open": float(row["Open"]),
                "high": float(row["High"]),
                "low": float(row["Low"]),
                "close": float(row["Close"]),
                # NaN != NaN: index/sparse rows carry NaN volume.
                "volume": int(volume) if volume == volume else 0,
            }
        )
    # DALTON-HOOK(market-data-fallback): drop the break-time zero-volume bars
    # Yahoo pads CN/HK intraday with, the same placement rule the main
    # yfinance chain applies, so both legs return the same sessions — and do
    # it BEFORE the window filter below: a HK 12:30 hourly bar re-anchors to
    # the 13:00 reopen, so filtering first would drop it for a request that
    # starts at 13:00 and the session would begin at 14:00 instead.
    if canonical != "1day":
        rows = _drop_midday_break_bars(rows, display, canonical)
    start_ms = _yf_parse_exchange_bound_ms(start_date, display, is_end=False)
    end_ms = _yf_parse_exchange_bound_ms(end_date, display, is_end=True)
    return [
        r
        for r in rows
        if (start_ms is None or r["time"] >= start_ms)
        and (end_ms is None or r["time"] <= end_ms)
    ]


async def _fetch_stock_series(
    symbol: str,
    interval: str,
    start_date: Optional[str],
    end_date: Optional[str],
    names: Bounds = ("start_date", "end_date"),
    *,
    extended_hours: bool = False,  # DALTON-HOOK(stock-move-upgrade)
) -> tuple[Optional[dict], Optional[dict]]:
<<<<<<< HEAD
    """Fetch stock OHLCV: ginlix-data (CN daily, then US) → yfinance → FMP fallback (global).

    DALTON-HOOK(market-data-fallback): the yfinance-before-FMP order matches
    Dalton's market_data.providers (see the _yf import block).
=======
    """Fetch stock OHLCV: LangAlpha Data (CN daily, then US) → FMP fallback (global).
>>>>>>> upstream/main

    Returns ``(make_response_kwargs, None)`` on success or ``(None, error)``.
    The success kwargs carry canonical ``symbol``/``interval``, ``currency``,
    ``timezone``, ``data`` (ascending), the resolved ``source``, and for
    CN and HK listings the local-language ``name``, whichever source served
    the bars. *names* are the caller's names for the two bounds, which a
    refusal quotes.
    """
    # A bare ticker is the listing (COMP the stock, not the Nasdaq Composite);
    # only an index spelling (^GSPC, I:SPX, SPX.INDEX) asks for index bars.
    resolved = _resolve(symbol, asset_class=AssetClass.EQUITY)
    (name, _), (ok, err) = await asyncio.gather(
        _names.display_names(resolved[1]),
        _fetch_stock_bars(
            resolved, interval, start_date, end_date, names, extended_hours=extended_hours
        ),
    )
    if ok is not None:
        ok.update(_series_labels(ok, resolved[4], ok["interval"]))
        if name:
            ok["name"] = name
    return ok, err


async def _fetch_stock_bars(
    resolved: _Resolved,
    interval: str,
    start_date: Optional[str],
    end_date: Optional[str],
    names: Bounds = ("start_date", "end_date"),
    *,
    extended_hours: bool = False,  # DALTON-HOOK(stock-move-upgrade)
) -> tuple[Optional[dict], Optional[dict]]:
    display, legacy, currency, timezone, ref = resolved
    canonical, err = _resolve_interval(interval, _STOCK_INTERVALS, symbol=display)
    if err is not None:
        return None, err

    intraday = canonical not in DAILY_INTERVALS
    if intraday and (not start_date or not end_date):
        return None, make_error(
            "invalid_argument",
            f"{names[0]} and {names[1]} are required for intraday intervals "
            "(YYYY-MM-DD or YYYY-MM-DD HH:MM).",
            symbol=display,
            interval=canonical,
        )

    # CN A-shares, daily bars only: LangAlpha Data's minute history is short, so
    # CN intraday stays on the existing fallbacks.
    if intraday or symbol_market(legacy) != "cn":
        return await _fetch_chain_bars(
            resolved, canonical, start_date, end_date, names, extended_hours=extended_hours
        )

    # A caller's bad bounds are refused here, before tushare is asked, so they
    # never read as a tushare failure.
    try:
        daily_days(start_date, end_date, names)
    except DateBoundError as e:
        return None, error_from_exception(e, "FMP fetch failed.", symbol=display, interval=canonical)

    # The window runs back from the end the caller gave, else from today.
    cn_start = start_date
    if not start_date:
        try:
            end = datetime.strptime((end_date or "")[:10], "%Y-%m-%d")
        except ValueError:
            end = datetime.now(_tz.utc)
        cn_start = (end - timedelta(days=_CN_DEFAULT_DAILY_DAYS)).strftime("%Y-%m-%d")
    try:
        fetched = await _cn.get_daily(legacy, cn_start, end_date)
    except httpx.HTTPError as exc:
        # An upstream miss (a 503, a 429, a dropped connection) is expected and
        # the chain answers instead, so one line is enough.
        failed = _http_miss(exc)
        logger.warning("LangAlpha Data CN daily unavailable for %s: %s", display, failed)
    except Exception as exc:  # noqa: BLE001 - the chain answers instead
        failed = type(exc).__name__
        logger.warning("LangAlpha Data CN daily failed for %s", display, exc_info=True)
    else:
        if fetched.bars:
            return {
                "data": _display_rows(fetched.bars, legacy, intraday=False),
                "source": "tushare",
                "symbol": display,
                "interval": canonical,
                "currency": currency,
                "timezone": timezone,
                # The series' coverage flag marks sessions missing inside the
                # window (a refetch that failed), not a cap cutting either end.
                "incomplete": fetched.truncated,
            }, None
        return await _fetch_chain_bars(
            resolved, canonical, start_date, end_date, names, extended_hours=extended_hours
        )
    # A failed tushare read is not a miss: the chain's rows name it, and with
    # none the read is an error.
    ok, err = await _fetch_chain_bars(
        resolved, canonical, start_date, end_date, names, extended_hours=extended_hours
    )
    if ok is not None and ok["data"]:
        return {**ok, "fallback_from": "tushare"}, None
    if err is not None:
        return None, {**err, "detail": f"tushare failed ({failed}) and {err['detail']}"}
    return None, make_error(
        "upstream_error",
        f"tushare failed ({failed}) and FMP has no rows for this listing",
        symbol=display,
        interval=canonical,
    )


async def _fetch_chain_bars(
    resolved: _Resolved,
    canonical: str,
    start_date: Optional[str],
    end_date: Optional[str],
    names: Bounds,
    *,
    extended_hours: bool = False,  # DALTON-HOOK(stock-move-upgrade)
) -> tuple[Optional[dict], Optional[dict]]:
    """Bars from LangAlpha Data's US tier, else FMP, in the shape of ``_fetch_stock_bars``."""
    display, legacy, currency, timezone, ref = resolved
    intraday = canonical not in DAILY_INTERVALS

    # A daily window is read here, in the caller's words, before the US tier
    # is asked: that tier reads only a whole window, so an undated read gets
    # the one FMP would serve it and reaches the same source as a dated one.
    yf_start, yf_end = start_date, end_date
    if not intraday:
        try:
            yf_start, yf_end = daily_days(start_date, end_date, names)
            start_date, end_date = whole_daily_days(start_date, end_date, names)
        except DateBoundError as e:
            return None, error_from_exception(
                e, "FMP fetch failed.", symbol=display, interval=canonical
            )

    # The legacy spelling of a family index is bare (GSPC), which every vendor
    # reads as a stock ticker: FMP takes the request spelling (^GSPC), Massive
    # its I:SPX index ticker.
    family = ref is not None and is_family_index(ref)
    fmp_symbol = display

    # LangAlpha Data's US tier: US equities, and US family indexes on the index
    # market. A foreign family index has no tier and goes straight to FMP, as
    # does one the protocol does not know, which it homes on a US venue only
    # by default.
    if not family:
        langalpha_data_result = await _langalpha_data.fetch_stock_data(legacy, canonical, start_date, end_date)
    elif ref.index_family in _US_INDEX_FAMILIES:
        langalpha_data_result = await _langalpha_data.fetch_stock_data(
            f"I:{ref.index_family}", canonical, start_date, end_date, market="index"
        )
    else:
        langalpha_data_result = None
    # What this read answers when FMP has no rows for it.
    miss: Optional[tuple[Optional[dict], Optional[dict]]] = None
    if isinstance(langalpha_data_result, dict):
        status = langalpha_data_result.get("status")
        err = error_from_upstream(
            langalpha_data_result.get("error", "LangAlpha Data request failed"),
            status=status,
            symbol=display,
            interval=canonical,
        )
        if status not in (401, 403):
            return None, err
        # A refused credential says nothing about the request, so FMP may still
        # answer it. The refusal stays the error unless FMP returns rows.
        logger.warning("LangAlpha Data refused the credential for %s: %s", display, err["detail"])
        miss = None, err
    elif langalpha_data_result is not None:
        # Already-normalized display rows, descending → flip to ascending.
        tier = {
            "data": list(reversed(langalpha_data_result.bars)),
            "source": "langalpha-data",
            "symbol": display,
            "interval": canonical,
            "currency": currency,
            "timezone": timezone,
            "truncated": langalpha_data_result.truncated,
        }
        if populated(langalpha_data_result.bars):
            return tier, None
        # No bars is a miss too: Massive answers a range older than its history
        # with none (AAPL in 1995), which FMP still holds. The empty answer
        # stands unless FMP returns rows.
        miss = tier, None

    # DALTON-HOOK(market-data-fallback): free yfinance answers ahead of FMP
    # (Dalton's market_data.providers order — see the _yf import block). Any
    # miss — no library, unsupported interval, empty history, an error — falls
    # through to FMP unchanged; partial coverage of start_date also tries FMP
    # first and falls back to the partial yfinance bars with a coverage note.
    places = minor_unit_places(legacy)
    partial_yf: Optional[dict] = None
    if _yf is not None and canonical in _YF_INTERVALS:
        try:
            yf_rows = await asyncio.to_thread(
                _yf_fetch_history,
                display,
                canonical,
                yf_start,
                yf_end,
                extended_hours=extended_hours,
            )
        except Exception:  # noqa: BLE001 - soft miss, chain continues
            logger.warning("yfinance history failed for %s", display, exc_info=True)
            yf_rows = []
        if yf_rows:
            yf_data = _filter_display_rows_to_window(
                _display_rows(yf_rows, legacy, intraday=intraday, places=places),
                yf_start,
                yf_end,
                intraday=intraday,
            )
            if yf_data:
                if _yf_covers_start(
                    yf_data,
                    yf_start,
                    intraday=intraday,
                    display=display,
                    interval=canonical,
                    extended_hours=extended_hours,
                ):
                    return {
                        "data": yf_data,
                        "source": "yfinance",
                        "symbol": display,
                        "interval": canonical,
                        "currency": currency,
                        "timezone": timezone,
                    }, None
                actual_start = yf_data[0]["date"]
                actual_end = yf_data[-1]["date"]
                # DALTON-HOOK(market-data-fallback): the FMP clause is stamped
                # when this partial answer is actually returned — a 200 with no
                # rows for the window is "FMP has no data there", not an
                # unavailable fallback.
                partial_yf = {
                    "data": yf_data,
                    "source": "yfinance",
                    "symbol": display,
                    "interval": canonical,
                    "currency": currency,
                    "timezone": timezone,
                    "note": (
                        f"yfinance partial coverage: actual covered range is "
                        f"{actual_start} to {actual_end} (requested start_date={yf_start}"
                    ),
                }

    def _partial_with_outcome(outcome: str) -> tuple[dict, None]:
        return {**partial_yf, "note": f"{partial_yf['note']}; {outcome})"}, None

    # DALTON-HOOK(market-data-fallback): FMP fallback (all markets; converts GBX/pence to pounds).
    try:
        client = await get_fmp_client()
    except Exception:  # noqa: BLE001
        if partial_yf is not None:  # DALTON-HOOK(market-data-fallback)
            return _partial_with_outcome("FMP fallback unavailable")
        return miss or (None, make_error(
            "client_unavailable",
            "FMP client unavailable (FMP_API_KEY not configured).",
            symbol=display,
        ))

    window = None
    try:
        # An intraday bound FMP would drop, or a reversed window, is refused
        # here, as the hosted tools refuse it (mcp_servers/_dates.py). The
        # LangAlpha Data tier above sends both on to this read rather than
        # answering them.
        if canonical in DAILY_INTERVALS:
            rows = await client.get_stock_price(fmp_symbol, from_date=start_date, to_date=end_date)
        else:
            window = intraday_window(start_date, end_date, timezone, names=names)
            rows = await client.get_intraday_chart(
                fmp_symbol, canonical,
                from_date=window.from_day, to_date=window.to_day,
                **({"extended": True} if extended_hours else {}),  # DALTON-HOOK(stock-move-upgrade)
            )
    except Exception as e:  # noqa: BLE001
        if partial_yf is not None:  # DALTON-HOOK(market-data-fallback)
            return _partial_with_outcome("FMP fallback unavailable")
        return miss or (None, error_from_exception(
            e, "FMP fetch failed.", symbol=display, interval=canonical
        ))
    if not isinstance(rows or [], list):
        # FMP answers some failures with a 200 and an error object, not rows.
        if partial_yf is not None:  # DALTON-HOOK(market-data-fallback)
            return _partial_with_outcome("FMP fallback unavailable")
        return miss or (None, make_error(
            "upstream_error", "FMP fetch failed.", symbol=display, interval=canonical
        ))
    truncated = getattr(rows, "truncated", False)
    if window is not None:
        rows = window.rows(rows or [])

    data = _display_rows(rows or [], legacy, intraday=intraday, places=places)
    if not data and partial_yf is not None:  # DALTON-HOOK(market-data-fallback)
        # A 200 with no rows for the window: FMP has no data there, the
        # fallback itself is fine.
        return _partial_with_outcome("FMP 无该区间数据")
    if miss and not data:
        return miss
    return {
        "data": data,
        "source": "fmp",
        "symbol": display,
        "interval": canonical,
        "currency": currency,
        "timezone": timezone,
        "truncated": truncated,
    }, None


# ---------------------------------------------------------------------------
# MCP server + tools
# ---------------------------------------------------------------------------

mcp = MCPServer("PriceDataMCP", lifespan=_lifespan)


_NAME_ECHO = described(STR, "Local-language company name; CN and HK listings only, omitted elsewhere.")

_OUT_GET_STOCK_DATA = output_model(
    "GetStockDataOut",
    envelope_schema(
        RECORDS,
        frame=("symbol", "interval", "currency", "timezone"),
        echo={
            **BAR_LABELS, "name": _NAME_ECHO, "truncated": TRUNCATED, "incomplete": INCOMPLETE,
            "fallback_from": FALLBACK_FROM,
        },
    ),
)


@mcp.tool()
async def get_stock_data(
    symbol: str,
    interval: str = "1day",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    extended_hours: bool = False,  # DALTON-HOOK(stock-move-upgrade)
) -> _OUT_GET_STOCK_DATA:
    """Fetch OHLCV price bars for a stock.

    Intervals: 1min|5min|15min|30min|1hour|4hour|1day. Intraday needs start_date
    and end_date.

    Args:
        symbol: Ticker — US "AAPL", HK "0700.HK", A-share "600519.SH", LSE "VOD.L", futures "NQ=F", index "^TNX".
        interval: See above.
        start_date: "YYYY-MM-DD[ HH:MM]".
        end_date: Same format.
        extended_hours: Include pre/post-market intraday bars (default False).

    Returns:
        dict: {symbol, interval, currency?, timezone, count, data, source,
        price_treatment, name?, in_progress?, truncated?, incomplete?}. data:
        list of {date, open, high, low, close, volume} ascending (oldest first);
        date exchange-local "YYYY-MM-DD[ HH:MM:SS]"; prices in `currency` major
        units. price_treatment: raw|split_adjusted|dividend_adjusted.
        in_progress: date of a forming last bar; some daily feeds omit it.
        truncated: true if a size cap cut the oldest bars. incomplete: true if
        bars in the window are missing. On error: {error: <code>, detail}.
    """
    env, err = await _fetch_stock_series(
        symbol, interval, start_date, end_date, extended_hours=extended_hours
    )
    if err is not None:
        return err
    return make_response(**env)


_OUT_GET_ASSET_DATA = output_model(
    "GetAssetDataOut",
    envelope_schema(
        RECORDS,
        frame=("symbol", "interval", "currency", "timezone"),
        echo={
            "asset_type": STR, **BAR_LABELS, "name": _NAME_ECHO,
            "truncated": TRUNCATED, "incomplete": INCOMPLETE, "fallback_from": FALLBACK_FROM,
        },
    ),
)


@mcp.tool()
async def get_asset_data(
    symbol: str,
    asset_type: str,
    interval: str = "1day",
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    extended_hours: bool = False,  # DALTON-HOOK(stock-move-upgrade)
) -> _OUT_GET_ASSET_DATA:
    """Fetch OHLCV bars for a stock, commodity, crypto, or forex pair.

    Intervals: 1min|5min|1hour|1day; intraday needs dates.

    Args:
        symbol: Commodity "GCUSD"/"CL=F", crypto "BTCUSD", forex "EURUSD".
        asset_type: stock|commodity|crypto|forex.
        interval: See above.
        from_date: "YYYY-MM-DD[ HH:MM]".
        to_date: Same format.
        extended_hours: Include pre/post-market intraday bars (default False).

    Returns:
        dict: {symbol, asset_type, interval, currency?, timezone, count, data,
        source, price_treatment, name?, in_progress?, truncated?, incomplete?}.
        data: list of {date, open, high, low, close, volume} ascending; date
        exchange-local "YYYY-MM-DD[ HH:MM:SS]"; prices in `currency` major
        units. price_treatment: raw|split_adjusted|dividend_adjusted.
        in_progress: date of a forming last bar. truncated: true if a size cap
        cut the oldest bars. incomplete: true if bars in the window are missing.
        On error: {error: <code>, detail}.
    """
    at = asset_type.lower().strip()
    if at not in {"stock", "commodity", "crypto", "forex"}:
        return make_error(
            "invalid_argument",
            f"Invalid asset_type {asset_type!r}.",
            supported=["stock", "commodity", "crypto", "forex"],
        )

    if at == "stock":
        env, err = await _fetch_stock_series(  # DALTON-HOOK(stock-move-upgrade)
            symbol, interval, from_date, to_date, FROM_TO, extended_hours=extended_hours  # DALTON-HOOK(stock-move-upgrade)
        )  # DALTON-HOOK(stock-move-upgrade)
        if err is not None:
            return err
        env["asset_type"] = at
        return make_response(**env)

    # commodity / crypto / forex — FMP direct (the provider chain and LangAlpha Data
    # cover equities/indexes only). Currency + timezone from canonical identity.
    hint = {"crypto": AssetClass.CRYPTO, "forex": AssetClass.FX}.get(at)
    display, _legacy, currency, timezone, ref = _resolve(symbol, asset_class=hint)
    # FMP spells a pair as one run (BTCUSD, EURUSD), however the caller did,
    # so the BTC-USD this tool answers with can be sent back.
    pair = ref is not None and ref.asset_class in (AssetClass.CRYPTO, AssetClass.FX)
    fmp_symbol = ref.symbol.replace("-", "") if pair else symbol
    if at == "commodity" and ref is not None:
        # A commodity keeps CME Globex hours, settling at its 16:00 Chicago halt,
        # and adjusts for nothing. FMP labels it in New York time, the zone the
        # ref keeps.
        ref = ref.model_copy(update={"mic": FUTURES_MIC, "calendar_id": FUTURES_MIC})
    canonical, err = _resolve_interval(interval, _ASSET_INTERVALS, symbol=display)
    if err is not None:
        return err

    intraday = canonical not in DAILY_INTERVALS
    if intraday and (not from_date or not to_date):
        return make_error(
            "invalid_argument",
            "from_date and to_date are required for intraday intervals "
            "(YYYY-MM-DD or YYYY-MM-DD HH:MM).",
            symbol=display,
            interval=canonical,
        )

    try:
        client = await get_fmp_client()
    except Exception:  # noqa: BLE001
        return make_error(
            "client_unavailable",
            "FMP client unavailable (FMP_API_KEY not configured).",
            symbol=display,
        )

    window = None
    try:
        # Bounds are read as the hosted tools read them (mcp_servers/_dates.py).
        ext_kw = {"extended": True} if extended_hours else {}  # DALTON-HOOK(stock-move-upgrade)
        if canonical in DAILY_INTERVALS:
            if at == "commodity":
                lo, hi = commodity_daily_days(from_date, to_date)
                rows = await client.get_commodity_price(symbol, from_date=lo, to_date=hi)
            else:
                lo, hi = daily_days(from_date, to_date)
                if at == "crypto":
                    rows = await client.get_crypto_price(fmp_symbol, from_date=lo, to_date=hi)
                else:
                    rows = await client.get_forex_price(fmp_symbol, from_date=lo, to_date=hi)
        elif at == "commodity":
            # FMP labels a commodity in New York time, the zone its envelope
            # states, so its labels stand.
            window = intraday_window(from_date, to_date, NEW_YORK)
            rows = await client.get_commodity_intraday_chart(
                symbol, canonical, from_date=window.from_day, to_date=window.to_day,
                **ext_kw,  # DALTON-HOOK(stock-move-upgrade)
            )
        else:
            # FMP labels a pair in New York time too, but its envelope states
            # UTC: the window is read there and the labels rewritten into it.
            window = intraday_window(from_date, to_date, timezone, labels=NEW_YORK)
            if at == "crypto":
                rows = await client.get_crypto_intraday_chart(
                    fmp_symbol, canonical, from_date=window.from_day, to_date=window.to_day,
                    **ext_kw,  # DALTON-HOOK(stock-move-upgrade)
                )
            else:
                rows = await client.get_forex_intraday_chart(
                    fmp_symbol, canonical, from_date=window.from_day, to_date=window.to_day,
                    **ext_kw,  # DALTON-HOOK(stock-move-upgrade)
                )
    except Exception as e:  # noqa: BLE001
        return error_from_exception(
            e, "FMP fetch failed.", symbol=display, interval=canonical
        )
    truncated = getattr(rows, "truncated", False)
    if window is not None and isinstance(rows, list):
        rows = window.rows(rows)

    env = {
        "data": _display_rows(rows or [], symbol, intraday=intraday),
        "source": "fmp",
        "symbol": display,
        "interval": canonical,
        "currency": currency,
        "timezone": timezone,
        "truncated": truncated,
        "asset_type": at,
    }
    return make_response(**env, **_series_labels(env, ref, canonical))


_OUT_GET_SHORT_DATA = output_model(
    "GetShortDataOut",
    envelope_schema(
        RECORDS_BY_KEY,
        frame=("symbol", "timezone"),
        echo={
            "data_type": STR,
            "errors": described(
                OBJECT, "Per-section upstream errors on partial success."
            ),
        },
    ),
)


@mcp.tool()
async def get_short_data(
    symbol: str,
    data_type: Literal["short_interest", "short_volume", "both"] = "both",
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    limit: int = 20,
) -> _OUT_GET_SHORT_DATA:
    """Fetch short interest and/or short volume for a US stock.

    Short interest is FINRA bi-monthly (settlement_date); short volume is daily
    off-exchange (date).

    Args:
        symbol: Stock ticker, e.g. "AAPL".
        data_type: "short_interest", "short_volume", or "both" (default).
        from_date: "YYYY-MM-DD" start filter (optional).
        to_date: "YYYY-MM-DD" end filter (optional).
        limit: Max records per section (default 20, max 50000).

    Returns:
        dict: {symbol, timezone, count, data, source, data_type}. data is a dict
        of {short_interest, short_volume} lists (requested sections only), newest
        first. Record fields are vendor-native (e.g. settlement_date);
        short_volume_ratio is a percent (43.3 = 43.3%). Partial failures appear
        in an `errors` map. On error: {error: <code>, detail}.
    """
    display, legacy, _currency, timezone, ref = _resolve(symbol, asset_class=AssetClass.EQUITY)

    # FINRA's figures cover US listings only, so another market's listing would
    # read as one with no short activity. A venue the protocol does not know stays.
    if ref is not None and market_of(ref) not in ("us", "other"):
        return make_error(
            "invalid_argument",
            f"Short data covers US listings only; {display} is not one.",
            symbol=display,
            data_type=data_type,
        )

    if not await _langalpha_data.ensure():
        return make_error(
            "client_unavailable",
            "Short data needs LangAlpha Data, which is not configured on this deployment.",
            symbol=display,
        )

    raw = await _langalpha_data.fetch_short_data(
        legacy, data_type=data_type, from_date=from_date, to_date=to_date, limit=limit,
    )

    data: dict[str, list] = {}
    errors: dict[str, str] = {}
    for section in ("short_interest", "short_volume"):
        if section in raw:
            data[section] = raw[section]
        if f"{section}_error" in raw:
            errors[section] = raw[f"{section}_error"]

    if not data:
        return make_error(
            "upstream_error",
            "; ".join(errors.values()) or "No short data returned.",
            symbol=display,
            data_type=data_type,
        )

    extra: dict[str, Any] = {"data_type": data_type}
    if errors:
        extra["errors"] = errors
    return make_response(
        data,
        source="langalpha-data",
        symbol=display,
        timezone=timezone,
        **extra,
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")
