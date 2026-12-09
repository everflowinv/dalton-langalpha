"""Dalton trading-day price trigger guard.

Enforces regular-session-only evaluation, an isolated validated ``previous_close``
reference store (``service._dalton_move_refs``), and at-most-once-per-trading-day
triggering per ``(user_id, symbol, direction, trading_date)`` backed by the
``dalton_price_move_firings`` unique table in a single Postgres transaction with
a Redis fast pre-check. Only applies to Dalton stock-move automations; all other
price automations keep their baseline behavior untouched.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple
from uuid import uuid4

from market_protocol import AssetClass, InstrumentRef, MarketPhase, market_of, to_canonical
from market_protocol.calendars import get_calendar
from src.dalton.market_calendar import (
    is_market_trading_day,
    previous_market_trading_day,
)
from src.data_client.instrument_clock import clock_for_ref
from src.server.models.automation import (
    MarketType,
    PriceConditionType,
    PriceTriggerConfig,
)

logger = logging.getLogger(__name__)

_DALTON_MOVE_NAME_RE = re.compile(
    r"^dalton-[a-z0-9._-]+-move-(up|down)(?:\.json)?$",
    re.IGNORECASE,
)

_EXTENDED_OR_CLOSED_STATUSES = frozenset(
    {
        "early_trading",
        "late_trading",
        "closed",
        "pre",
        "post",
        "pre_market",
        "after_hours",
    }
)

_EXTENDED_MODES = frozenset({"pre", "post"})

_NON_US_AUCTION_OR_PREOPEN_STATUSES = _EXTENDED_OR_CLOSED_STATUSES | frozenset(
    {
        "auction",
        "opening_auction",
        "call_auction",
        "closing_auction",
        "pre_open",
        "pre_opening",
        "preopen",
        "lunch",
        "break",
        "halted",
        "suspended",
    }
)

_HK_CN_MARKETS = frozenset({"hk", "cn"})

_PREV_CLOSE_REL_TOL = 1e-3
_PREV_CLOSE_ABS_TOL = 1e-4
_DAILY_VERIFY_PAD_DAYS = 1
# Pause before retrying a daily lookup that failed or found no traded bar.
_DAILY_VERIFY_RETRY_SECONDS = 300.0
_SERVICE_USER_ID = "langalpha-service"

_MIN_LOCK_TTL_SECONDS = 300
_DEFAULT_LOCK_TTL_SECONDS = 86400


def _positive(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) and num > 0 else None


def listing_ref(
    bare_symbol: str, watched_market: Optional[MarketType] = None
) -> InstrumentRef:
    """Resolve ``bare_symbol`` into the ``InstrumentRef`` of its trading venue."""
    return to_canonical(
        bare_symbol.upper(),
        asset_class=(
            AssetClass.INDEX
            if watched_market == MarketType.INDEX
            else AssetClass.EQUITY
        ),
    )


def classify_dalton_price_move(
    automation: Mapping[str, Any],
    config: Optional[PriceTriggerConfig] = None,
) -> Optional[str]:
    """Identify a Dalton stock-move automation and return its direction
    (``'up'`` or ``'down'``), or ``None`` if ``automation`` is not a Dalton
    stock-move price trigger.

    Both task identification and direction resolution go through this single
    function so Python and database deduplication always agree.
    """
    meta = automation.get("metadata")
    is_kind_move = (
        isinstance(meta, Mapping) and meta.get("dalton_kind") == "price_move"
    )

    name = str(automation.get("name") or "").strip()
    name_match = _DALTON_MOVE_NAME_RE.match(name)

    file_name = str(automation.get("file_name") or "").strip()
    file_match = _DALTON_MOVE_NAME_RE.match(file_name)

    if not is_kind_move and name_match is None and file_match is None:
        return None

    if isinstance(meta, Mapping):
        raw_dir = str(meta.get("direction") or "").strip().lower()
        if raw_dir in ("up", "down"):
            return raw_dir

    if name_match is not None:
        return name_match.group(1).lower()
    if file_match is not None:
        return file_match.group(1).lower()

    for label in (name.lower(), file_name.lower()):
        if label.endswith("-move-up") or label.endswith("-move-up.json"):
            return "up"
        if label.endswith("-move-down") or label.endswith("-move-down.json"):
            return "down"

    if config is None:
        parsed = automation.get("_parsed_config")
        if isinstance(parsed, PriceTriggerConfig):
            config = parsed
        else:
            raw_cfg = automation.get("trigger_config")
            if isinstance(raw_cfg, Mapping):
                try:
                    config = PriceTriggerConfig(**raw_cfg)
                except Exception:
                    config = None

    if config is not None:
        for cond in config.conditions:
            if cond.type in (
                PriceConditionType.PCT_CHANGE_ABOVE,
                PriceConditionType.PRICE_ABOVE,
            ):
                return "up"
            if cond.type in (
                PriceConditionType.PCT_CHANGE_BELOW,
                PriceConditionType.PRICE_BELOW,
            ):
                return "down"
    return "move"


def is_dalton_price_move_automation(automation: Mapping[str, Any]) -> bool:
    """Return True iff ``automation`` is a Dalton stock-move price trigger."""
    return classify_dalton_price_move(automation) is not None


def resolve_move_direction(
    automation: Mapping[str, Any],
    config: Optional[PriceTriggerConfig] = None,
) -> str:
    """Resolve trigger direction (``'up'`` or ``'down'``) using the same
    classifier that identifies Dalton stock-move automations.
    """
    return classify_dalton_price_move(automation, config) or "move"


def trading_session_date(
    bare_symbol: str,
    watched_market: Optional[MarketType],
    now: datetime,
) -> Optional[str]:
    """Return ``YYYY-MM-DD`` in the venue's timezone when ``now`` is in regular
    trading hours on a trading day, else ``None``.
    """
    try:
        ref = listing_ref(bare_symbol, watched_market)
        clock = clock_for_ref(ref)
        if clock.phase(now) is not MarketPhase.REGULAR:
            return None
        day = now.astimezone(clock.tz).date()
        market = market_of(ref)
        if market in _HK_CN_MARKETS:
            if not is_market_trading_day(market, day, calendar=clock):
                return None
        elif not clock.is_trading_day(day):
            return None
        return day.isoformat()
    except Exception:
        logger.warning(
            "[DaltonPriceTrigger] Could not resolve trading session for %s",
            bare_symbol,
            exc_info=True,
        )
        return None


def _raw_ts_to_ms(raw_ts: float) -> int:
    """Convert Unix seconds or milliseconds to epoch milliseconds."""
    ts_sec = raw_ts / 1000.0 if raw_ts > 1e11 else float(raw_ts)
    return int(ts_sec * 1000)


def _timestamp_to_venue_date_iso(
    raw_ts: float,
    bare_symbol: str,
    watched_market: Optional[MarketType],
) -> Optional[str]:
    """Convert epoch ms (or seconds) to ``YYYY-MM-DD`` in the venue's timezone."""
    try:
        clock = clock_for_ref(listing_ref(bare_symbol, watched_market))
        ts_sec = raw_ts / 1000.0 if raw_ts > 1e11 else float(raw_ts)
        dt = datetime.fromtimestamp(ts_sec, tz=timezone.utc).astimezone(clock.tz)
        return dt.date().isoformat()
    except Exception:
        return None


def _is_hk_cn_listing(
    bare_symbol: str, watched_market: Optional[MarketType]
) -> bool:
    """Return True iff the listing trades on HK or CN (A-share) venues."""
    try:
        return market_of(listing_ref(bare_symbol, watched_market)) in _HK_CN_MARKETS
    except Exception:
        return False


def _hk_cn_session_info(
    bare_symbol: str,
    watched_market: Optional[MarketType],
    now: datetime,
) -> Optional[Tuple[str, str, int, Any]]:
    """For an HK/CN listing in REGULAR trading hours, return
    ``(today_iso, expected_prev_iso, open_ms, cal)``, else ``None``.
    """
    try:
        ref = listing_ref(bare_symbol, watched_market)
        clock = clock_for_ref(ref)
        if clock.phase(now) is not MarketPhase.REGULAR:
            return None
        cal = get_calendar(ref.calendar_id)
        today_date = now.astimezone(cal.tz).date()
        market = market_of(ref)
        if market in _HK_CN_MARKETS:
            if not is_market_trading_day(market, today_date, calendar=cal):
                return None
            open_ms = cal.session_open_ms(today_date)
            prev_date = previous_market_trading_day(market, today_date, calendar=cal)
        else:
            if not cal.is_trading_day(today_date):
                return None
            open_ms = cal.session_open_ms(today_date)
            prev_date = cal.previous_session(today_date)
        if open_ms is None or prev_date is None:
            return None
        return today_date.isoformat(), prev_date.isoformat(), open_ms, cal
    except Exception:
        logger.info(
            "[DaltonPriceTrigger] Skipping %s: unable to resolve HK/CN trading calendar",
            bare_symbol,
        )
        return None


def _validate_hk_cn_basic_snapshot(
    bare_symbol: str,
    snapshot: Mapping[str, Any],
    today_iso: str,
    open_ms: int,
    cal: Any,
    *,
    log_skip: bool,
) -> Optional[Tuple[float, float, float]]:
    """Validate HK/CN continuous-session status, prices, and print timestamp.

    Rejects auction/pre-open statuses, missing timestamps, and any quote whose
    ``regular_as_of`` (falling back to ``as_of``) is before today's continuous
    trading open (09:30 for HK/CN).
    """
    market_status = str(snapshot.get("market_status") or "").strip().lower()
    if market_status in _NON_US_AUCTION_OR_PREOPEN_STATUSES:
        if log_skip:
            logger.info(
                "[DaltonPriceTrigger] Skipping %s: HK/CN snapshot market_status=%r is outside continuous session",
                bare_symbol,
                market_status,
            )
        return None

    ext_mode = str(snapshot.get("extended_hours_mode") or "").strip().lower()
    if ext_mode in _EXTENDED_MODES:
        if log_skip:
            logger.info(
                "[DaltonPriceTrigger] Skipping %s: HK/CN snapshot extended_hours_mode=%r",
                bare_symbol,
                ext_mode,
            )
        return None

    regular_price = _positive(snapshot.get("price"))
    prev_close = _positive(snapshot.get("previous_close"))
    if regular_price is None or prev_close is None:
        return None
    day_open = _positive(snapshot.get("open")) or 0.0

    for date_key in (
        "reference_date",
        "regular_trading_date",
        "trading_date",
        "session_date",
    ):
        raw_date = snapshot.get(date_key)
        if raw_date is not None and str(raw_date).strip():
            date_iso = str(raw_date).strip()[:10]
            if date_iso != today_iso:
                if log_skip:
                    logger.info(
                        "[DaltonPriceTrigger] Skipping %s: snapshot %s=%s does not match today %s",
                        bare_symbol,
                        date_key,
                        date_iso,
                        today_iso,
                    )
                return None

    reg_ts = _positive(snapshot.get("regular_as_of"))
    if reg_ts is None:
        reg_ts = _positive(snapshot.get("as_of"))
    if reg_ts is None:
        if log_skip:
            logger.info(
                "[DaltonPriceTrigger] Skipping %s: HK/CN snapshot missing regular_as_of/as_of timestamp",
                bare_symbol,
            )
        return None

    ts_ms = _raw_ts_to_ms(reg_ts)
    try:
        print_dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).astimezone(cal.tz)
    except (OverflowError, OSError, ValueError):
        if log_skip:
            logger.info(
                "[DaltonPriceTrigger] Skipping %s: HK/CN snapshot has unreadable timestamp=%s",
                bare_symbol,
                reg_ts,
            )
        return None

    if print_dt.date().isoformat() != today_iso or ts_ms < open_ms:
        if log_skip:
            logger.info(
                "[DaltonPriceTrigger] Skipping %s: HK/CN snapshot print time %s is before today's continuous open",
                bare_symbol,
                print_dt.isoformat(),
            )
        return None

    return regular_price, prev_close, day_open


def _bar_venue_date_iso(bar: Mapping[str, Any], tz: Any) -> Optional[str]:
    raw_date = bar.get("date")
    if isinstance(raw_date, str) and len(raw_date.strip()) >= 10:
        return raw_date.strip()[:10]
    raw_ts = _positive(bar.get("time"))
    if raw_ts is None:
        return None
    try:
        ts_sec = raw_ts / 1000.0 if raw_ts > 1e11 else float(raw_ts)
        return datetime.fromtimestamp(ts_sec, tz=timezone.utc).astimezone(tz).date().isoformat()
    except Exception:
        return None


def _daily_close_for_date(
    bars: Any, expected_prev_iso: str, tz: Any
) -> Optional[float]:
    """Return the close of the traded (volume > 0) daily bar on ``expected_prev_iso``."""
    if not isinstance(bars, Iterable) or isinstance(bars, (str, bytes, Mapping)):
        return None
    for bar in bars:
        if not isinstance(bar, Mapping):
            continue
        if _bar_venue_date_iso(bar, tz) == expected_prev_iso:
            close = _positive(bar.get("close"))
            volume = _positive(bar.get("volume"))
            if close is not None and volume is not None:
                return close
    return None


def _latest_daily_date_before(
    bars: Any, today_iso: str, tz: Any
) -> Optional[str]:
    if not isinstance(bars, Iterable) or isinstance(bars, (str, bytes, Mapping)):
        return None
    dates = [
        d
        for bar in bars
        if isinstance(bar, Mapping)
        and (d := _bar_venue_date_iso(bar, tz)) is not None
        and d < today_iso
    ]
    return max(dates, default=None)


def extract_today_regular_snapshot(
    bare_symbol: str,
    watched_market: Optional[MarketType],
    snapshot: Mapping[str, Any],
    now: datetime,
) -> Optional[Tuple[str, float, float, float]]:
    """Validate that ``now`` is in regular trading hours and ``snapshot`` holds
    today's regular-session price and today's refreshed ``previous_close``.

    For HK and CN (A-share) venues, also enforces that the print timestamp is
    at or after today's continuous trading open (09:30 for HK/CN) and that
    ``previous_close_date`` matches the exchange's previous trading day.

    Returns ``(trading_date_iso, regular_price, previous_close, day_open)`` or
    ``None`` when outside regular session, during extended/auction hours, or
    when the quote/reference price cannot be confirmed for today's trading day.
    """
    if _is_hk_cn_listing(bare_symbol, watched_market):
        session_info = _hk_cn_session_info(bare_symbol, watched_market, now)
        if session_info is None:
            return None
        today_iso, expected_prev_iso, open_ms, cal = session_info
        basic = _validate_hk_cn_basic_snapshot(
            bare_symbol, snapshot, today_iso, open_ms, cal, log_skip=True
        )
        if basic is None:
            return None
        regular_price, prev_close, day_open = basic

        raw_prev_date = snapshot.get("previous_close_date")
        if raw_prev_date is None or not str(raw_prev_date).strip():
            logger.info(
                "[DaltonPriceTrigger] Skipping %s: HK/CN snapshot missing confirmed previous_close_date (expected %s)",
                bare_symbol,
                expected_prev_iso,
            )
            return None
        prev_date_iso = str(raw_prev_date).strip()[:10]
        if prev_date_iso != expected_prev_iso:
            logger.info(
                "[DaltonPriceTrigger] Skipping %s: HK/CN previous_close_date=%s does not match expected previous trading day %s",
                bare_symbol,
                prev_date_iso,
                expected_prev_iso,
            )
            return None
        confirmed_close = _positive(snapshot.get("previous_close_confirmed"))
        if confirmed_close is not None:
            if not math.isclose(
                prev_close,
                confirmed_close,
                rel_tol=_PREV_CLOSE_REL_TOL,
                abs_tol=_PREV_CLOSE_ABS_TOL,
            ):
                logger.info(
                    "[DaltonPriceTrigger] Skipping %s: HK/CN snapshot previous_close=%.4f does not match %s confirmed daily close=%.4f",
                    bare_symbol,
                    prev_close,
                    expected_prev_iso,
                    confirmed_close,
                )
                return None
            prev_close = confirmed_close
        return today_iso, regular_price, prev_close, day_open

    today_iso = trading_session_date(bare_symbol, watched_market, now)
    if today_iso is None:
        return None

    market_status = str(snapshot.get("market_status") or "").strip().lower()
    if market_status in _EXTENDED_OR_CLOSED_STATUSES:
        return None

    ext_mode = str(snapshot.get("extended_hours_mode") or "").strip().lower()
    if ext_mode in _EXTENDED_MODES:
        return None

    regular_price = _positive(snapshot.get("price"))
    prev_close = _positive(snapshot.get("previous_close"))
    if regular_price is None or prev_close is None:
        return None
    day_open = _positive(snapshot.get("open")) or 0.0

    explicit_date_matched = False
    for date_key in (
        "reference_date",
        "previous_close_date",
        "regular_trading_date",
        "trading_date",
        "session_date",
    ):
        raw_date = snapshot.get(date_key)
        if raw_date is not None and str(raw_date).strip():
            if str(raw_date).strip()[:10] != today_iso:
                return None
            explicit_date_matched = True

    reg_ts = _positive(snapshot.get("regular_as_of"))
    if reg_ts is None:
        reg_ts = _positive(snapshot.get("as_of"))

    if reg_ts is not None:
        print_date_iso = _timestamp_to_venue_date_iso(
            reg_ts, bare_symbol, watched_market
        )
        if print_date_iso != today_iso:
            return None
    elif not explicit_date_matched:
        return None

    return today_iso, regular_price, prev_close, day_open


def should_poll_us_symbol(
    bare_symbol: str,
    watched_market: Optional[MarketType],
    automations: Iterable[Mapping[str, Any]],
    now: datetime,
) -> bool:
    """Skip US fallback polling outside regular hours only when every automation
    on ``bare_symbol`` is a Dalton price-move automation.
    """
    auto_list = list(automations)
    if auto_list and all(is_dalton_price_move_automation(a) for a in auto_list):
        return trading_session_date(bare_symbol, watched_market, now) is not None
    return True


def _resolve_service(target: Any) -> Any:
    """Resolve ``PriceMonitorService`` from either the service or its evaluator."""
    return getattr(target, "_service", None) or target


def get_dalton_move_refs(target: Any) -> Dict[Tuple[str, Optional[MarketType]], Dict[str, Any]]:
    """Return the isolated Dalton validated reference store
    ``service._dalton_move_refs``, keyed by the ``(symbol, market)`` listing:
    one bare symbol can be watched in two markets at once (HSI the US ticker
    and the Hang Seng), and each listing's reference must stand alone.
    """
    service = _resolve_service(target)
    refs = getattr(service, "_dalton_move_refs", None)
    if refs is None:
        refs = {}
        setattr(service, "_dalton_move_refs", refs)
    return refs


def _get_prev_close_verify_cache(
    target: Any,
) -> Dict[Tuple[str, Optional[MarketType], str, float], Optional[float]]:
    """Per-service cache of HK/CN daily-bar verification outcomes keyed by
    ``(symbol, market, trading_date, snapshot_prev_close)`` → confirmed traded
    daily close (volume > 0) or ``None`` when verification failed/mismatched.
    """
    service = _resolve_service(target)
    cache = getattr(service, "_dalton_prev_close_verify_cache", None)
    if cache is None:
        cache = {}
        setattr(service, "_dalton_prev_close_verify_cache", cache)
    return cache


def _get_prev_close_retry_after(target: Any) -> Dict[Any, float]:
    """Per-service monotonic time before which a failed daily lookup is not retried."""
    service = _resolve_service(target)
    store = getattr(service, "_dalton_prev_close_retry_after", None)
    if store is None:
        store = {}
        setattr(service, "_dalton_prev_close_retry_after", store)
    return store


def _get_confirmed_daily_closes(
    target: Any,
) -> Dict[Tuple[str, Optional[MarketType], str], float]:
    """Per-service store of confirmed traded (volume > 0) previous-session
    daily closes keyed by ``(symbol, market, trading_date)``.

    Only populated from an actual traded daily bar (via ``provider.get_daily``
    or Yahoo's ``previous_close_confirmed``). Never populated from an
    unverified snapshot ``previous_close``.
    """
    service = _resolve_service(target)
    store = getattr(service, "_dalton_confirmed_daily_closes", None)
    if store is None:
        store = {}
        setattr(service, "_dalton_confirmed_daily_closes", store)
    return store


def _record_confirmed_daily_close(
    target: Any,
    listing: Tuple[str, Optional[MarketType]],
    today_iso: str,
    daily_close: float,
) -> None:
    store = _get_confirmed_daily_closes(target)
    sym, watched_market = listing
    stale_keys = [
        k for k in store if k[0] == sym and k[1] == watched_market and k[2] != today_iso
    ]
    for k in stale_keys:
        store.pop(k, None)
    store[(sym, watched_market, today_iso)] = daily_close


def _cache_prev_close_verification(
    target: Any,
    listing: Tuple[str, Optional[MarketType]],
    today_iso: str,
    prev_close_key: float,
    confirmed_close: Optional[float],
) -> None:
    cache = _get_prev_close_verify_cache(target)
    sym, watched_market = listing
    stale_keys = [
        k for k in cache if k[0] == sym and k[1] == watched_market and k[2] != today_iso
    ]
    for k in stale_keys:
        cache.pop(k, None)
    cache[(sym, watched_market, today_iso, prev_close_key)] = confirmed_close


def symbol_has_dalton_move(
    target: Any, bare_symbol: str, watched_market: Optional[MarketType]
) -> bool:
    """Return True iff the ``(bare_symbol, watched_market)`` listing currently
    has a Dalton price-move automation in ``_symbol_automations``.

    Upstream keys the map by listings, so the market is part of the identity:
    a Dalton automation on HSI/stock says nothing about HSI/index, and a
    reference refresh on one listing must not steal or clear the other's.
    """
    service = _resolve_service(target)
    autos = getattr(service, "_symbol_automations", {}).get(
        (bare_symbol.upper(), watched_market), ()
    )
    return any(is_dalton_price_move_automation(a) for a in autos)


def _store_validated_reference(
    target: Any,
    bare_symbol: str,
    watched_market: Optional[MarketType],
    validated: Optional[Tuple[str, float, float, float]],
    snapshot: Mapping[str, Any],
    now: datetime,
) -> Optional[str]:
    sym = bare_symbol.upper()
    listing = (sym, watched_market)
    refs = get_dalton_move_refs(target)
    if validated is not None:
        today_iso, _, prev_close, day_open = validated
        raw_prev_date = snapshot.get("previous_close_date")
        prev_date_iso = (
            str(raw_prev_date).strip()[:10]
            if raw_prev_date is not None and str(raw_prev_date).strip()
            else None
        )
        confirmed_from_bar = _positive(snapshot.get("previous_close_confirmed"))
        confirmed_store = _get_confirmed_daily_closes(target)
        locked_daily = confirmed_store.get((sym, watched_market, today_iso))
        daily_confirmed = False
        if locked_daily is not None:
            prev_close = locked_daily
            daily_confirmed = True
        elif confirmed_from_bar is not None and prev_date_iso is not None:
            prev_close = confirmed_from_bar
            daily_confirmed = True
            _record_confirmed_daily_close(target, listing, today_iso, confirmed_from_bar)
        entry: Dict[str, Any] = {
            "previous_close": prev_close,
            "day_open": day_open,
            "trading_date": today_iso,
        }
        if prev_date_iso is not None:
            entry["previous_close_date"] = prev_date_iso
        if daily_confirmed:
            entry["daily_confirmed"] = True
        refs[listing] = entry
        return today_iso

    today_iso = trading_session_date(sym, watched_market, now)
    existing = refs.get(listing)
    if existing is not None and existing.get("trading_date") == today_iso and today_iso is not None:
        return today_iso

    refs.pop(listing, None)
    return None


def record_snapshot_reference(
    target: Any,
    bare_symbol: str,
    snapshot: Mapping[str, Any],
    watched_market: Optional[MarketType],
    now: datetime,
) -> Optional[str]:
    """Write to the isolated ``_dalton_move_refs`` store ONLY when
    ``extract_today_regular_snapshot`` succeeds. Never reads or mutates
    ``evaluator._reference_prices``. Keyed by the listing, so a same-named
    symbol in another market keeps its own reference.
    """
    sym = bare_symbol.upper()
    validated = extract_today_regular_snapshot(sym, watched_market, snapshot, now)
    return _store_validated_reference(target, sym, watched_market, validated, snapshot, now)


def refresh_dalton_reference_if_needed(
    target: Any,
    bare_symbol: str,
    snapshot: Mapping[str, Any],
    watched_market: Optional[MarketType],
    now: datetime,
) -> Optional[str]:
    """Update ``_dalton_move_refs`` only when the ``(bare_symbol,
    watched_market)`` listing currently has at least one Dalton price-move
    automation in ``_symbol_automations``.
    """
    if not symbol_has_dalton_move(target, bare_symbol, watched_market):
        get_dalton_move_refs(target).pop((bare_symbol.upper(), watched_market), None)
        return None
    return record_snapshot_reference(
        target, bare_symbol, snapshot, watched_market, now
    )


def can_evaluate_automation(
    target: Any,
    automation: Mapping[str, Any],
    config: PriceTriggerConfig,
    now: datetime,
) -> bool:
    """Return True if ``automation`` may be evaluated at ``now``.

    Non-Dalton automations always return ``True``. Dalton move automations
    check only the isolated ``_dalton_move_refs`` store.
    """
    if not is_dalton_price_move_automation(automation):
        return True

    listing = (config.symbol.upper(), config.market)
    today_iso = trading_session_date(config.symbol.upper(), config.market, now)
    if today_iso is None:
        return False

    ref_entry = get_dalton_move_refs(target).get(listing)
    if not isinstance(ref_entry, Mapping):
        return False
    if ref_entry.get("trading_date") != today_iso:
        return False
    if (_positive(ref_entry.get("previous_close")) or 0.0) <= 0:
        return False
    return True


def evaluate_dalton_move_conditions(
    target: Any,
    automation: Mapping[str, Any],
    config: PriceTriggerConfig,
    current_price: float,
    now: datetime,
) -> bool:
    """Evaluate all conditions for a Dalton price-move automation reading ONLY
    from the isolated ``_dalton_move_refs`` store.
    """
    if not can_evaluate_automation(target, automation, config, now):
        return False

    listing = (config.symbol.upper(), config.market)
    ref_entry = get_dalton_move_refs(target).get(listing) or {}

    for condition in config.conditions:
        if condition.type == PriceConditionType.PRICE_ABOVE:
            if not (current_price > condition.value):
                return False
        elif condition.type == PriceConditionType.PRICE_BELOW:
            if not (current_price < condition.value):
                return False
        elif condition.type in (
            PriceConditionType.PCT_CHANGE_ABOVE,
            PriceConditionType.PCT_CHANGE_BELOW,
        ):
            ref_price = _positive(ref_entry.get(condition.reference)) or 0.0
            if ref_price <= 0:
                return False
            pct_change = ((current_price - ref_price) / ref_price) * 100.0
            if condition.type == PriceConditionType.PCT_CHANGE_ABOVE:
                if not (pct_change > condition.value):
                    return False
            else:
                if not (pct_change < -condition.value):
                    return False
        else:
            return False
    return True


async def evaluate_and_trigger_dalton_move(
    service: Any,
    automation: Dict[str, Any],
    config: PriceTriggerConfig,
    current_price: float,
    now: datetime,
) -> bool:
    """Evaluate a Dalton move automation against ``service._dalton_move_refs``
    and trigger at most once per trading day if all conditions hold.
    """
    if not evaluate_dalton_move_conditions(
        service, automation, config, current_price, now
    ):
        return False
    return await try_trigger_dalton_price_move(
        service, automation, config, current_price, now
    )


async def _resolve_hk_cn_prev_close_date(
    service: Any,
    bare_symbol: str,
    watched_market: Optional[MarketType],
    snapshot: Mapping[str, Any],
    now: datetime,
) -> Optional[Mapping[str, Any]]:
    """Resolve and verify an HK/CN snapshot's ``previous_close`` against the
    prior trading day's traded (volume > 0) daily close.

    Priority:
      1. If a traded daily close is already confirmed for ``(listing, today)``
         (from an earlier ``get_daily`` or Yahoo ``previous_close_confirmed``),
         compare the snapshot's ``previous_close`` against it directly — this
         overrides any earlier failure entry in ``_dalton_prev_close_verify_cache``
         and never issues another ``get_daily`` call.
      2. If the snapshot carries ``previous_close_date == expected_prev_iso``
         and ``previous_close_confirmed`` (Yahoo traded daily close), verify
         and record that daily close.
      3. Otherwise (dateless snapshot), consult ``_dalton_prev_close_verify_cache``
         and on miss fetch daily bars around ``expected_prev_iso`` (requiring
         ``volume > 0``). Unverified snapshot ``previous_close`` values are
         never stored as confirmed daily closes.
    """
    session_info = _hk_cn_session_info(bare_symbol, watched_market, now)
    if session_info is None:
        return snapshot
    today_iso, expected_prev_iso, open_ms, cal = session_info

    basic = _validate_hk_cn_basic_snapshot(
        bare_symbol, snapshot, today_iso, open_ms, cal, log_skip=False
    )
    if basic is None:
        return snapshot
    _, prev_close, _ = basic

    raw_prev_date = snapshot.get("previous_close_date")
    prev_date_iso = (
        str(raw_prev_date).strip()[:10]
        if raw_prev_date is not None and str(raw_prev_date).strip()
        else None
    )
    if prev_date_iso is not None and prev_date_iso != expected_prev_iso:
        return snapshot

    sym = bare_symbol.upper()
    listing = (sym, watched_market)
    prev_close_key = round(prev_close, 6)
    verify_cache = _get_prev_close_verify_cache(service)
    cache_key = (sym, watched_market, today_iso, prev_close_key)

    # 1. Confirmed traded daily close takes precedence over failure cache.
    confirmed_daily = _get_confirmed_daily_closes(service).get(
        (sym, watched_market, today_iso)
    )
    if confirmed_daily is not None:
        if math.isclose(
            prev_close,
            confirmed_daily,
            rel_tol=_PREV_CLOSE_REL_TOL,
            abs_tol=_PREV_CLOSE_ABS_TOL,
        ):
            _cache_prev_close_verification(
                service, listing, today_iso, prev_close_key, confirmed_daily
            )
            return {
                **snapshot,
                "previous_close": confirmed_daily,
                "previous_close_date": expected_prev_iso,
                "previous_close_confirmed": confirmed_daily,
            }
        if cache_key not in verify_cache:
            logger.info(
                "[DaltonPriceTrigger] Skipping %s: snapshot previous_close=%.4f does not match %s confirmed daily close=%.4f",
                bare_symbol,
                prev_close,
                expected_prev_iso,
                confirmed_daily,
            )
        _cache_prev_close_verification(
            service, listing, today_iso, prev_close_key, None
        )
        return None

    # 2. Dated snapshot (e.g. Yahoo hook): only record confirmed close when
    #    previous_close_confirmed from a volume > 0 daily bar is present.
    if prev_date_iso is not None:
        bar_close = _positive(snapshot.get("previous_close_confirmed"))
        if bar_close is None:
            return snapshot
        if not math.isclose(
            prev_close,
            bar_close,
            rel_tol=_PREV_CLOSE_REL_TOL,
            abs_tol=_PREV_CLOSE_ABS_TOL,
        ):
            logger.info(
                "[DaltonPriceTrigger] Skipping %s: snapshot previous_close=%.4f does not match %s confirmed daily close=%.4f",
                bare_symbol,
                prev_close,
                expected_prev_iso,
                bar_close,
            )
            return None
        _record_confirmed_daily_close(service, listing, today_iso, bar_close)
        _cache_prev_close_verification(
            service, listing, today_iso, prev_close_key, bar_close
        )
        return {
            **snapshot,
            "previous_close": bar_close,
            "previous_close_date": expected_prev_iso,
            "previous_close_confirmed": bar_close,
        }

    # 3. Dateless snapshot: check per-(listing, day, prev_close) verify cache.
    if cache_key in verify_cache:
        cached_daily = verify_cache[cache_key]
        if cached_daily is None:
            return None
        return {
            **snapshot,
            "previous_close": cached_daily,
            "previous_close_date": expected_prev_iso,
            "previous_close_confirmed": cached_daily,
        }

    # A failed or empty daily lookup is retried after a short pause rather than
    # held for the day: one timeout at the open must not silence the listing.
    retry_after = _get_prev_close_retry_after(service)
    for stale in [k for k in retry_after if k[2] != today_iso]:
        retry_after.pop(stale, None)
    if time.monotonic() < retry_after.get(cache_key, 0.0):
        return None

    try:
        from src.data_client import get_market_data_provider

        provider = await get_market_data_provider()
        expected_prev_date = date.fromisoformat(expected_prev_iso)
        from_date = (
            expected_prev_date - timedelta(days=_DAILY_VERIFY_PAD_DAYS)
        ).isoformat()
        bars = await provider.get_daily(
            symbol=bare_symbol,
            from_date=from_date,
            to_date=expected_prev_iso,
            is_index=(watched_market == MarketType.INDEX),
            user_id=_SERVICE_USER_ID,
        )
    except Exception:
        retry_after[cache_key] = time.monotonic() + _DAILY_VERIFY_RETRY_SECONDS
        logger.info(
            "[DaltonPriceTrigger] Skipping %s: unable to fetch daily bars to verify previous_close for %s",
            bare_symbol,
            expected_prev_iso,
        )
        return None

    daily_close = _daily_close_for_date(bars, expected_prev_iso, cal.tz)
    if daily_close is None:
        retry_after[cache_key] = time.monotonic() + _DAILY_VERIFY_RETRY_SECONDS
        latest_date = _latest_daily_date_before(bars, today_iso, cal.tz)
        logger.info(
            "[DaltonPriceTrigger] Skipping %s: daily bars have no traded close (volume>0) for previous trading day %s (latest before %s is %s)",
            bare_symbol,
            expected_prev_iso,
            today_iso,
            latest_date,
        )
        return None

    _record_confirmed_daily_close(service, listing, today_iso, daily_close)

    if not math.isclose(
        prev_close,
        daily_close,
        rel_tol=_PREV_CLOSE_REL_TOL,
        abs_tol=_PREV_CLOSE_ABS_TOL,
    ):
        _cache_prev_close_verification(
            service, listing, today_iso, prev_close_key, None
        )
        logger.info(
            "[DaltonPriceTrigger] Skipping %s: snapshot previous_close=%.4f does not match %s daily close=%.4f",
            bare_symbol,
            prev_close,
            expected_prev_iso,
            daily_close,
        )
        return None

    _cache_prev_close_verification(
        service, listing, today_iso, prev_close_key, daily_close
    )
    return {
        **snapshot,
        "previous_close": daily_close,
        "previous_close_date": expected_prev_iso,
        "previous_close_confirmed": daily_close,
    }


async def process_polled_snapshot(
    service: Any,
    bare_symbol: str,
    watched_market: Optional[MarketType],
    snapshot: Mapping[str, Any],
    now: datetime,
) -> Optional[list[Dict[str, Any]]]:
    """Process only Dalton price-move automations on ``bare_symbol`` and return
    the remaining non-Dalton automations for the upstream loop to handle.

    ``watched_market`` is the market of the listing the poll fetched the
    snapshot under (upstream keys ``_symbol_automations`` by
    ``(symbol, market)``).

    Returns ``list(automations)`` immediately when ``bare_symbol`` has no Dalton
    price-move automations. When ``bare_symbol`` has Dalton price-move
    automations, evaluates only ``dalton_autos`` against ``service._dalton_move_refs``
    and returns ``normal_autos`` if any exist, or ``None`` when all automations
    on ``bare_symbol`` are Dalton price-move automations.
    """
    automations = list(service._symbol_automations.get((bare_symbol, watched_market), []))
    dalton_autos = [a for a in automations if is_dalton_price_move_automation(a)]
    if not dalton_autos:
        get_dalton_move_refs(service).pop((bare_symbol.upper(), watched_market), None)
        return automations

    normal_autos = [a for a in automations if not is_dalton_price_move_automation(a)]
    market = watched_market

    effective_snapshot: Mapping[str, Any] = snapshot
    if _is_hk_cn_listing(bare_symbol, market):
        resolved = await _resolve_hk_cn_prev_close_date(
            service, bare_symbol, market, snapshot, now
        )
        if resolved is None:
            _store_validated_reference(service, bare_symbol, market, None, snapshot, now)
            return normal_autos or None
        effective_snapshot = resolved

    validated = extract_today_regular_snapshot(bare_symbol, market, effective_snapshot, now)
    _store_validated_reference(service, bare_symbol, market, validated, effective_snapshot, now)
    if validated is None:
        return normal_autos or None

    _, regular_price, _, _ = validated
    for auto in dalton_autos:
        try:
            await service._evaluate_and_trigger(auto, regular_price)
        except Exception:
            logger.error(
                "[DaltonPriceTrigger] Poll eval error for %s",
                auto.get("automation_id"),
                exc_info=True,
            )
    return normal_autos or None


def day_trigger_lock_key(
    user_id: str,
    symbol: str,
    direction: str,
    trading_date: str,
) -> str:
    """Per-user Redis key for ``(user_id, symbol, direction, trading_date)``.

    Deliberately without the market: Dalton creates stock-move automations
    only with ``market=stock``, so a same-named stock and index can never both
    hold one, and the daily dedup (this key and the
    ``dalton_price_move_firings`` unique constraint) stays symbol-scoped.
    """
    return (
        f"dalton:price_trigger:{user_id}:{symbol.upper()}:"
        f"{direction.lower()}:{trading_date}"
    )


def day_trigger_lock_ttl(
    symbol: str,
    watched_market: Optional[MarketType],
    now: datetime,
) -> int:
    """Compute lock TTL in seconds covering the current trading day until at
    least the next regular session open.
    """
    try:
        clock = clock_for_ref(listing_ref(symbol, watched_market))
        until_next_open = int(clock.seconds_until_next_session_open(now))
        return max(until_next_open, _DEFAULT_LOCK_TTL_SECONDS, _MIN_LOCK_TTL_SECONDS)
    except Exception:
        return _DEFAULT_LOCK_TTL_SECONDS


async def _redis_lock_exists(lock_key: str) -> bool:
    """Fast pre-check in Redis: return True only when ``lock_key`` is known to exist."""
    try:
        from src.utils.cache.redis_cache import get_cache_client

        cache = get_cache_client()
        if (
            cache is not None
            and getattr(cache, "enabled", False)
            and getattr(cache, "client", None)
        ):
            get_fn = getattr(cache.client, "get", None)
            if callable(get_fn):
                val = await get_fn(lock_key)
                return val is not None and val is not False
    except Exception:
        logger.warning(
            "[DaltonPriceTrigger] Redis pre-check failed for %s; falling through to DB transaction",
            lock_key,
            exc_info=True,
        )
    return False


async def _set_day_lock_redis(
    lock_key: str,
    lock_value: str,
    lock_ttl: int,
) -> None:
    """Write ``lock_key`` to Redis after the DB transaction has committed."""
    try:
        from src.utils.cache.redis_cache import get_cache_client

        cache = get_cache_client()
        if (
            cache is not None
            and getattr(cache, "enabled", False)
            and getattr(cache, "client", None)
        ):
            await cache.client.set(lock_key, lock_value, nx=True, ex=lock_ttl)
    except Exception:
        logger.warning(
            "[DaltonPriceTrigger] Redis post-claim write failed for %s",
            lock_key,
            exc_info=True,
        )


async def claim_dalton_price_move_firing(
    *,
    automation_id: str,
    user_id: str,
    symbol: str,
    direction: str,
    trading_date_iso: str,
    server_id: str,
) -> Tuple[Optional[str], bool]:
    """Atomically deduplicate via ``dalton_price_move_firings`` and claim the
    firing in a single Postgres transaction.

    Inside one ``conn.transaction()``:
      1. ``INSERT INTO dalton_price_move_firings ... ON CONFLICT DO NOTHING RETURNING automation_id``;
      2. If no row is returned, return ``(None, True)`` (already fired today);
      3. Otherwise claim ``automations`` and insert into ``automation_executions``.

    Returns ``(execution_id, already_triggered_today)``.
    """
    from src.server.database.pool import get_db_connection

    sym_upper = symbol.upper()
    dir_lower = direction.lower()
    execution_id = str(uuid4())

    async with get_db_connection() as conn:
        async with conn.transaction():
            from src.server.database.backend_drain import is_draining_in_txn

            if await is_draining_in_txn(conn):
                return None, False
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO dalton_price_move_firings (
                        user_id, symbol, direction, trading_date, automation_id
                    )
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (user_id, symbol, direction, trading_date) DO NOTHING
                    RETURNING automation_id
                    """,
                    (
                        user_id,
                        sym_upper,
                        dir_lower,
                        trading_date_iso,
                        automation_id,
                    ),
                )
                if await cur.fetchone() is None:
                    return None, True

                await cur.execute(
                    """
                    UPDATE automations
                    SET status = 'executing', next_run_at = NULL, last_run_at = NOW()
                    WHERE automation_id = %s AND user_id = %s AND status = 'active'
                    """,
                    (automation_id, user_id),
                )
                if cur.rowcount == 0:
                    await cur.execute(
                        """
                        DELETE FROM dalton_price_move_firings
                        WHERE user_id = %s AND symbol = %s
                          AND direction = %s AND trading_date = %s
                        """,
                        (user_id, sym_upper, dir_lower, trading_date_iso),
                    )
                    return None, False

                await cur.execute(
                    """
                    INSERT INTO automation_executions (
                        automation_execution_id, automation_id,
                        status, scheduled_at, server_id, created_at,
                        heartbeat_at, llm_model, reasoning_effort, llm_model_system_only,
                        snapshot_taken
                    )
                    SELECT vals.execution_id, a.automation_id,
                           'pending', NOW(), vals.server_id, NOW(), NOW(),
                           a.llm_model, a.reasoning_effort,
                           COALESCE((a.metadata->>'llm_model_system_only')::boolean, FALSE),
                           TRUE
                    FROM (VALUES (%s::uuid, %s::uuid, %s::text))
                        AS vals(execution_id, automation_id, server_id)
                    JOIN automations a ON a.automation_id = vals.automation_id
                    """,
                    (execution_id, automation_id, server_id),
                )
    return execution_id, False


async def try_trigger_dalton_price_move(
    service: Any,
    automation: Dict[str, Any],
    config: PriceTriggerConfig,
    current_price: float,
    now: datetime,
) -> bool:
    """Attempt to trigger a Dalton price-move automation.

    Uses Redis only as a fast pre-check, then executes the
    ``dalton_price_move_firings`` unique-constraint insert + execution claim in
    a single Postgres transaction, and writes the Redis key after commit.
    """
    from src.server.database.backend_drain import is_backend_draining

    if await is_backend_draining(ignore_closed_pool=True):
        logger.info(
            "[DaltonPriceTrigger] Backend is draining; deferring price-move automation %s",
            automation.get("automation_id"),
        )
        return False

    symbol = config.symbol.upper()
    today_iso = trading_session_date(symbol, config.market, now)
    if today_iso is None:
        return False

    if not can_evaluate_automation(service, automation, config, now):
        return False

    direction = classify_dalton_price_move(automation, config)
    if direction is None:
        return False

    user_id = str(automation.get("user_id") or "")
    lock_key = day_trigger_lock_key(user_id, symbol, direction, today_iso)
    lock_ttl = day_trigger_lock_ttl(symbol, config.market, now)
    automation_id = str(automation["automation_id"])
    lock_value = json.dumps(
        {
            "automation_id": automation_id,
            "user_id": user_id,
            "symbol": symbol,
            "direction": direction,
            "trading_date": today_iso,
            "price": current_price,
            "triggered_at": now.astimezone(timezone.utc).isoformat(),
        }
    )

    if await _redis_lock_exists(lock_key):
        return False

    from src.server.services.automation_scheduler import AutomationScheduler

    scheduler = AutomationScheduler.get_instance()
    try:
        execution_id, already_triggered = await claim_dalton_price_move_firing(
            automation_id=automation_id,
            user_id=user_id,
            symbol=symbol,
            direction=direction,
            trading_date_iso=today_iso,
            server_id=scheduler.server_id,
        )
    except Exception:
        logger.error(
            "[DaltonPriceTrigger] Failed to claim firing for %s",
            automation_id,
            exc_info=True,
        )
        return False

    if already_triggered:
        await _set_day_lock_redis(lock_key, lock_value, lock_ttl)
        return False

    if execution_id is None:
        logger.info(
            "[DaltonPriceTrigger] Not triggering %s: no longer active",
            automation_id,
        )
        return False

    await _set_day_lock_redis(lock_key, lock_value, lock_ttl)
    scheduler.dispatch(
        automation, execution_id, name=f"price_exec_{automation_id[:8]}"
    )
    return True
