"""Service layer for per-user coverage roster, rule groups, Home YAML rendering, and earnings calendar mirror."""

from __future__ import annotations

import asyncio
import concurrent.futures
import copy
import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

from src.dalton.access_tiers import get_user_tier as get_identity_tier
from src.dalton.company_identity import is_company_system_user
from src.dalton.coverage.models import (
    DEDICATED_COMPANY_KEYS,
    TIER_ORDER,
    VALID_TIERS,
    _ensure_json_obj,
    build_coverage_doc,
    company_to_row,
    dump_coverage_yaml,
    extract_row_group_ids,
    extract_row_stale_group_ids,
    infer_market,
    make_new_company_dict,
    normalize_source,
    normalize_tier,
    preserve_row_internal_extra,
    row_to_company,
    validate_earnings_calendar_ledger,
)
from src.dalton.database import coverage as coverage_db
from src.dalton.profile import is_core_profile
from src.server.database import pool as _db_pool_mod

DEFAULT_COVERAGE_YAML: Path = (
    Path(__file__).resolve().parents[3] / "config" / "dalton" / "coverage.yaml"
)

logger = logging.getLogger(__name__)

_ORIG_LIST_COVERAGE_ROWS = coverage_db.list_coverage_rows
_ORIG_LIST_ALL_COVERAGE_ROWS = coverage_db.list_all_coverage_rows
_ORIG_GET_COVERAGE_ROW = coverage_db.get_coverage_row
_ORIG_COVERAGE_GET_DB_CONN = coverage_db.get_db_connection
_ORIG_POOL_GET_OR_CREATE = _db_pool_mod.get_or_create_pool
_ORIG_POOL_GET_DB_CONN = _db_pool_mod.get_db_connection

GROUP_REFRESH_INTERVAL_DAYS = 85

US_MAINBOARD_EXCHANGES: tuple[str, ...] = ("NMS", "NYQ", "NGM", "NCM", "ASE")
MAINBOARD_EXCHANGES: frozenset[str] = frozenset(
    {
        *US_MAINBOARD_EXCHANGES,
        "PCX",
        "BTS",
        "HKG",
        "SHH",
        "SHZ",
        "NASDAQ",
        "NYSE",
        "AMEX",
        "HKSE",
        "HKEX",
        "SSE",
        "SZSE",
    }
)
OTC_EXCHANGES: frozenset[str] = frozenset(
    {"PNK", "OQB", "OQX", "OTC", "OTCMKTS", "YHD", "OEM", "NAE", "GREY"}
)


class MarketDataUnavailable(RuntimeError):
    """Structured error raised when market data providers (yfinance / FMP) fail."""

    def __init__(
        self,
        provider: str,
        reason: str,
        *,
        status_code: int | None = None,
    ) -> None:
        self.provider = str(provider or "yfinance")
        self.reason = str(reason or "upstream data source unavailable")
        self.status_code = status_code
        super().__init__(f"{self.provider} data source error: {self.reason}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": "MarketDataUnavailable",
            "code": "MarketDataUnavailable",
            "provider": self.provider,
            "reason": self.reason,
            "status_code": self.status_code,
            "message": str(self),
        }


CoverageDataSourceError = MarketDataUnavailable


def _is_pool_not_open_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return (
        "pool is not open" in msg
        or "not initialized" in msg
        or "connection pool" in msg
        or "no running event loop" in msg
    )


def _can_reach_coverage_db(conn: Any = None) -> bool:
    """Return True when a DB connection/pool is open or a test monkeypatched coverage DB hooks."""
    if conn is not None:
        return True
    if (
        coverage_db.list_coverage_rows is not _ORIG_LIST_COVERAGE_ROWS
        or coverage_db.list_all_coverage_rows is not _ORIG_LIST_ALL_COVERAGE_ROWS
        or coverage_db.get_coverage_row is not _ORIG_GET_COVERAGE_ROW
        or coverage_db.get_db_connection is not _ORIG_COVERAGE_GET_DB_CONN
        or _db_pool_mod.get_or_create_pool is not _ORIG_POOL_GET_OR_CREATE
        or _db_pool_mod.get_db_connection is not _ORIG_POOL_GET_DB_CONN
    ):
        return True
    return any(
        not getattr(p, "closed", True)
        for p in _db_pool_mod._conversation_db_pool_cache.values()
    )


def invalidate_user_aliases_cache(user_id: str | None = None) -> None:
    """No-op hook retained for callers after coverage roster mutations."""
    _ = user_id


def _run_coro_sync(coro: Any) -> Any:
    """Run an async coroutine from a synchronous caller, handling active event loops safely."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(asyncio.run, coro)
        return future.result(timeout=15)


# ---------------------------------------------------------------------------
# Item 2: Per-user coverage read functions
# ---------------------------------------------------------------------------


async def get_user_coverage(
    user_id: str | None,
    *,
    conn: Any = None,
) -> dict[str, Any]:
    """Return the user's coverage document in the exact structure of `coverage.yaml`."""
    uid = str(user_id or "").strip()
    if not uid or not _can_reach_coverage_db(conn):
        return build_coverage_doc([])
    try:
        rows = await coverage_db.list_coverage_rows(uid, conn=conn)
    except Exception as exc:
        if _is_pool_not_open_error(exc):
            logger.debug("[DALTON_COVERAGE] DB pool not open in get_user_coverage(%s): %s", uid, exc)
            return build_coverage_doc([])
        raise

    companies = [row_to_company(r) for r in rows]
    units_unavailable = await _overlay_canonical_unit_workspaces(
        uid, companies, raw_rows=rows, conn=conn
    )
    latest_ts: str | None = None
    for r in rows:
        u_at = r.get("updated_at")
        if isinstance(u_at, datetime):
            iso = u_at.astimezone(timezone.utc).isoformat(timespec="seconds")
            if latest_ts is None or iso > latest_ts:
                latest_ts = iso
        elif isinstance(u_at, str) and u_at:
            if latest_ts is None or u_at > latest_ts:
                latest_ts = u_at

    as_of = latest_ts[:10] if latest_ts and len(latest_ts) >= 10 else date.today().isoformat()
    doc = build_coverage_doc(companies, as_of=as_of, generated_at=latest_ts)
    if units_unavailable:
        doc["units_unavailable"] = True
    return doc


@asynccontextmanager
async def _isolated_tx_step(conn: Any) -> AsyncIterator[None]:
    """Run a degradable query inside a SAVEPOINT so catching an error preserves the outer tx."""
    tx_fn = getattr(conn, "transaction", None) if conn is not None else None
    if callable(tx_fn):
        async with tx_fn():
            yield
        return
    yield


async def _caller_can_read_workspace(
    workspace_id: str,
    user_id: str,
    *,
    conn: Any = None,
) -> bool | None:
    """Return True if readable, False if denied/not-found, None if lookup failed."""
    wid = str(workspace_id or "").strip()
    uid = str(user_id or "").strip()
    if not wid or not uid:
        return False
    from fastapi import HTTPException
    from src.dalton.sharing import require_workspace_access

    try:
        async with _isolated_tx_step(conn):
            await require_workspace_access(
                wid, uid, channel="web", need="read", conn=conn
            )
        return True
    except HTTPException as exc:
        from src.dalton.sharing import OwnerTierUnavailable

        if isinstance(exc, OwnerTierUnavailable):
            # A 404 to HTTP clients, but for a binding already on record a failed
            # lookup of the owner's tier, not a confirmed denial.
            return None
        if exc.status_code in (403, 404):
            return False
        logger.warning(
            "[DALTON_COVERAGE] workspace read check failed (HTTP %s) for ws=%s user=%s: %s",
            exc.status_code,
            wid,
            uid,
            exc.detail,
        )
        return None
    except Exception as exc:
        if _is_pool_not_open_error(exc):
            return None
        logger.warning(
            "[DALTON_COVERAGE] workspace read check failed for ws=%s user=%s: %s",
            wid,
            uid,
            exc,
        )
        return None


def _clear_comp_workspace(comp: dict[str, Any]) -> None:
    ws_obj = (
        dict(comp["workspace"])
        if isinstance(comp.get("workspace"), Mapping)
        else {"name": comp.get("ticker")}
    )
    ws_obj["status"] = "none"
    ws_obj.pop("workspace_id", None)
    comp["workspace"] = ws_obj


async def _overlay_canonical_unit_workspaces(
    user_id: str,
    companies: list[dict[str, Any]],
    *,
    raw_rows: Sequence[Mapping[str, Any]] | None = None,
    conn: Any = None,
) -> bool:
    """Attach canonical ``workspace_id`` only for the lead analyst with current Web read access.

    When ``coverage_units`` is disabled, performs zero registry/permission queries
    and preserves persisted rows verbatim. When enabled, isolates queries in a
    SAVEPOINT, preserves ``workspace_id`` if a permission lookup itself errors,
    and returns True if any coverage-unit or access lookup degraded.
    """
    from src.dalton.coverage.identity import normalize_ticker_key
    from src.dalton.database import coverage_units as cu_db
    from src.dalton.settings import is_coverage_units_enabled

    if not companies or not is_coverage_units_enabled():
        return False

    synced_meta_by_ticker: dict[str, tuple[str, str, bool, str]] = {}
    for r in raw_rows or ():
        t = str(r.get("ticker") or "").strip().upper()
        extra = _ensure_json_obj(r.get("extra"), {})
        if isinstance(extra, Mapping):
            suid = str(extra.get("_synced_unit_id") or "").strip()
            sws = str(extra.get("_synced_workspace_id") or "").strip()
            swrote = (
                bool(extra.get("_synced_ws_written"))
                if "_synced_ws_written" in extra
                else bool(suid)
            )
            smanual = str(extra.get("_manual_workspace_id") or "").strip()
            if t and (suid or sws or smanual):
                synced_meta_by_ticker[t] = (suid, sws, swrote, smanual)

    unit_by_key: dict[str, dict[str, Any]] = {}
    unit_by_ws: dict[str, dict[str, Any]] = {}
    registry_unavailable = False
    units_unavailable = False
    try:
        async with _isolated_tx_step(conn):
            units = await cu_db.list_active_company_units_with_ticker(conn=conn)
    except Exception as exc:
        logger.warning(
            "[DALTON_COVERAGE] coverage unit registry unavailable for personal overlay (%s): %s",
            user_id,
            exc,
        )
        units = []
        registry_unavailable = True
        units_unavailable = True
    for u in units:
        key = normalize_ticker_key(u.get("ticker"))
        if key:
            unit_by_key[key] = u
        u_ws = str(u.get("workspace_id") or "").strip()
        if u_ws:
            unit_by_ws[u_ws] = u

    for comp in companies:
        t_up = str(comp.get("ticker") or "").strip().upper()
        key = normalize_ticker_key(t_up)
        unit = unit_by_key.get(key) if key else None
        ws_obj = (
            dict(comp["workspace"])
            if isinstance(comp.get("workspace"), Mapping)
            else None
        )
        persisted_ws = (
            str(ws_obj.get("workspace_id") or "").strip() if ws_obj is not None else ""
        )
        synced_uid, synced_ws, synced_wrote, manual_ws = synced_meta_by_ticker.get(
            t_up, ("", "", False, "")
        )
        is_manual_row = bool(persisted_ws and manual_ws and persisted_ws == manual_ws)

        async def _check_read(ws_id_target: str) -> bool | None:
            nonlocal units_unavailable
            res = await _caller_can_read_workspace(ws_id_target, user_id, conn=conn)
            if res is None:
                units_unavailable = True
            return res

        if unit is not None:
            lead_uid = str(
                unit.get("lead_analyst_user_id") or unit.get("owner_user_id") or ""
            ).strip()
            canon_ws = str(unit.get("workspace_id") or "").strip()
            unit_id = str(unit.get("unit_id") or "").strip()
            synced_matches_row = bool(
                synced_uid
                and synced_wrote
                and not is_manual_row
                and synced_uid == unit_id
                and (not synced_ws or persisted_ws == synced_ws)
            )
            if canon_ws and lead_uid == user_id:
                canon_read = await _check_read(canon_ws)
                if canon_read is True:
                    out_ws = dict(ws_obj or {"name": comp.get("ticker")})
                    out_ws["status"] = "active"
                    out_ws["workspace_id"] = canon_ws
                    comp["workspace"] = out_ws
                elif canon_read is None:
                    # Read check failed: keep manual/persisted binding intact; do not silently strip.
                    pass
                elif is_manual_row:
                    if persisted_ws == canon_ws:
                        _clear_comp_workspace(comp)
                    else:
                        persisted_read = await _check_read(persisted_ws)
                        if persisted_read is False:
                            _clear_comp_workspace(comp)
                elif not persisted_ws or persisted_ws == canon_ws or synced_matches_row:
                    _clear_comp_workspace(comp)
                else:
                    persisted_read = await _check_read(persisted_ws)
                    if persisted_read is False:
                        _clear_comp_workspace(comp)
            elif persisted_ws:
                ws_unit = unit_by_ws.get(persisted_ws)
                ws_unit_lead = (
                    str(
                        ws_unit.get("lead_analyst_user_id")
                        or ws_unit.get("owner_user_id")
                        or ""
                    ).strip()
                    if ws_unit is not None
                    else ""
                )
                if (
                    persisted_ws == canon_ws
                    or (ws_unit is not None and ws_unit_lead != user_id)
                    or (
                        not is_manual_row
                        and (
                            synced_matches_row
                            or (
                                synced_uid
                                and synced_wrote
                                and (not synced_ws or persisted_ws == synced_ws)
                            )
                        )
                    )
                ):
                    _clear_comp_workspace(comp)
                else:
                    persisted_read = await _check_read(persisted_ws)
                    if persisted_read is False:
                        _clear_comp_workspace(comp)
        elif persisted_ws:
            ws_unit = unit_by_ws.get(persisted_ws)
            ws_unit_lead = (
                str(
                    ws_unit.get("lead_analyst_user_id")
                    or ws_unit.get("owner_user_id")
                    or ""
                ).strip()
                if ws_unit is not None
                else ""
            )
            if (ws_unit is not None and ws_unit_lead != user_id) or (
                not registry_unavailable
                and not is_manual_row
                and synced_uid
                and synced_wrote
                and (not synced_ws or persisted_ws == synced_ws)
            ):
                _clear_comp_workspace(comp)
            else:
                persisted_read = await _check_read(persisted_ws)
                if persisted_read is False:
                    _clear_comp_workspace(comp)
    return units_unavailable


async def sync_lead_analyst_personal_coverage(
    unit: Mapping[str, Any],
    *,
    conn: Any = None,
    acquire_lock: bool = True,
) -> dict[str, Any] | None:
    """Idempotently upsert a bound listed company unit into its lead analyst's ``dalton_coverage``.

    Preserves existing ``tier`` and any personal ``workspace_id`` already set by
    the user (recording the unit sync only in ``_synced_unit_id`` /
    ``_synced_workspace_id``), defaults new rows to ``'core'`` with market
    inferred via ``normalize_ticker_key``, and attaches canonical ``workspace_id``
    when the row has no manual workspace (§6 Decision 2 / G6).
    """
    if (
        str(unit.get("kind") or "") != "company"
        or str(unit.get("status") or "") != "active"
    ):
        return None
    lead_uid = str(
        unit.get("lead_analyst_user_id") or unit.get("owner_user_id") or ""
    ).strip()
    ticker = str(unit.get("ticker") or "").strip().upper()
    ws_id = str(unit.get("workspace_id") or "").strip()
    unit_id = str(unit.get("unit_id") or "").strip()
    if not lead_uid or not ticker or not ws_id or not _can_reach_coverage_db(conn):
        return None

    from src.dalton.coverage.identity import infer_ticker_market, normalize_ticker_key

    display_name = str(unit.get("display_name") or "").strip() or ticker
    target_key = normalize_ticker_key(ticker)
    resolved_market = infer_ticker_market(target_key or ticker)

    async def _run_in_tx(c: Any) -> dict[str, Any] | None:
        if acquire_lock:
            await coverage_db.acquire_coverage_advisory_lock(c, lead_uid)
        existing_rows = await coverage_db.list_coverage_rows(lead_uid, conn=c)
        existing: dict[str, Any] | None = None
        for r in existing_rows:
            r_ticker = str(r.get("ticker") or "").strip().upper()
            if r_ticker == ticker or (
                target_key is not None and normalize_ticker_key(r_ticker) == target_key
            ):
                existing = r
                break

        if existing is not None:
            raw_extra = _ensure_json_obj(existing.get("extra"), {})
            raw_ws = (
                raw_extra.get("workspace")
                if isinstance(raw_extra, Mapping) and isinstance(raw_extra.get("workspace"), Mapping)
                else {}
            )
            existing_ws_id = str(raw_ws.get("workspace_id") or "").strip()
            existing_synced_uid = str(raw_extra.get("_synced_unit_id") or "").strip() if isinstance(raw_extra, Mapping) else ""
            existing_synced_ws = str(raw_extra.get("_synced_workspace_id") or "").strip() if isinstance(raw_extra, Mapping) else ""
            existing_manual_ws = str(raw_extra.get("_manual_workspace_id") or "").strip() if isinstance(raw_extra, Mapping) else ""
            wrote_flag_present = isinstance(raw_extra, Mapping) and "_synced_ws_written" in raw_extra
            prev_synced_wrote = (
                bool(raw_extra.get("_synced_ws_written"))
                if wrote_flag_present
                else bool(existing_synced_uid and (not existing_synced_ws or existing_ws_id == existing_synced_ws))
            )

            comp = row_to_company(existing)
            preserve_row_internal_extra(comp, existing)
            # Keep user's own workspace association untouched (even if its UUID
            # happens to equal canon_ws); mark manual associations explicitly so
            # subsequent clear_unit_from_personal_coverage leaves them intact.
            has_manual_ws = bool(
                existing_ws_id
                and (
                    (existing_manual_ws and existing_ws_id == existing_manual_ws)
                    or not prev_synced_wrote
                    or (existing_synced_ws and existing_ws_id != existing_synced_ws)
                )
            )
            if has_manual_ws:
                comp["_manual_workspace_id"] = existing_ws_id
                comp["_synced_ws_written"] = False
            else:
                ws_meta = (
                    dict(comp["workspace"])
                    if isinstance(comp.get("workspace"), Mapping)
                    else {"name": display_name}
                )
                ws_meta["name"] = ws_meta.get("name") or display_name
                ws_meta["status"] = "active"
                ws_meta["workspace_id"] = ws_id
                comp["workspace"] = ws_meta
                comp.pop("_manual_workspace_id", None)
                comp["_synced_ws_written"] = True
            if unit_id:
                comp["_synced_unit_id"] = unit_id
            comp["_synced_workspace_id"] = ws_id
            row_to_write = company_to_row(
                comp,
                user_id=lead_uid,
                source=str(existing.get("source") or "ui"),
                group_id=existing.get("group_id"),
                group_ids=extract_row_group_ids(existing),
                group_stale_ids=extract_row_stale_group_ids(existing),
            )
        else:
            extra_fields: dict[str, Any] = {
                "workspace": {
                    "name": display_name,
                    "status": "active",
                    "workspace_id": ws_id,
                },
                "_synced_workspace_id": ws_id,
                "_synced_ws_written": True,
            }
            if unit_id:
                extra_fields["_synced_unit_id"] = unit_id
            comp = make_new_company_dict(
                ticker,
                name=display_name,
                tier="core",
                market=resolved_market,
                has_active_workspace=True,
                extra_fields=extra_fields,
            )
            row_to_write = company_to_row(comp, user_id=lead_uid, source="ui")

        _, upserted = await coverage_db.upsert_coverage_rows(
            lead_uid, [row_to_write], conn=c
        )
        return upserted[0] if upserted else None

    try:
        if conn is not None:
            result = await _run_in_tx(conn)
        else:
            async with coverage_db.get_db_connection() as db_conn:
                async with db_conn.transaction():
                    result = await _run_in_tx(db_conn)
    except Exception as exc:
        if _is_pool_not_open_error(exc):
            return None
        raise

    invalidate_user_aliases_cache(lead_uid)
    return result


async def clear_unit_from_personal_coverage(
    unit: Mapping[str, Any],
    *,
    conn: Any = None,
    acquire_lock: bool = True,
) -> dict[str, Any] | None:
    """Clear only this unit's synced canonical ``workspace_id`` from ``lead_analyst_user_id``'s personal row."""
    if str(unit.get("kind") or "") != "company":
        return None
    lead_uid = str(
        unit.get("lead_analyst_user_id") or unit.get("owner_user_id") or ""
    ).strip()
    ticker = str(unit.get("ticker") or "").strip().upper()
    ws_id = str(unit.get("workspace_id") or "").strip()
    unit_id = str(unit.get("unit_id") or "").strip()
    if not lead_uid or not ticker or not unit_id or not _can_reach_coverage_db(conn):
        return None

    from src.dalton.coverage.identity import normalize_ticker_key

    target_key = normalize_ticker_key(ticker)

    async def _run_in_tx(c: Any) -> dict[str, Any] | None:
        if acquire_lock:
            await coverage_db.acquire_coverage_advisory_lock(c, lead_uid)
        existing_rows = await coverage_db.list_coverage_rows(lead_uid, conn=c)
        existing: dict[str, Any] | None = None
        for r in existing_rows:
            r_ticker = str(r.get("ticker") or "").strip().upper()
            if r_ticker == ticker or (
                target_key is not None and normalize_ticker_key(r_ticker) == target_key
            ):
                existing = r
                break
        if existing is None:
            return None

        raw_extra = _ensure_json_obj(existing.get("extra"), {})
        if not isinstance(raw_extra, Mapping):
            raw_extra = {}
        raw_ws = raw_extra.get("workspace") if isinstance(raw_extra.get("workspace"), Mapping) else {}
        row_ws_id = str(raw_ws.get("workspace_id") or "").strip()
        synced_uid = str(raw_extra.get("_synced_unit_id") or "").strip()
        synced_ws = str(raw_extra.get("_synced_workspace_id") or "").strip()
        manual_ws = str(raw_extra.get("_manual_workspace_id") or "").strip()
        # Never clear manual personal workspace associations solely on matching workspace_id.
        if synced_uid != unit_id:
            return None

        wrote_flag_present = "_synced_ws_written" in raw_extra
        synced_ws_written = (
            bool(raw_extra.get("_synced_ws_written"))
            if wrote_flag_present
            else bool(
                not manual_ws
                and (
                    not synced_ws
                    or row_ws_id == synced_ws
                    or (ws_id and row_ws_id == ws_id)
                )
            )
        )
        is_manual_row = bool(manual_ws and row_ws_id == manual_ws)

        comp = row_to_company(existing)
        preserve_row_internal_extra(comp, existing)
        for internal_key in ("_synced_unit_id", "_synced_workspace_id", "_synced_ws_written"):
            comp.pop(internal_key, None)
        if (
            synced_ws_written
            and not is_manual_row
            and (not synced_ws or row_ws_id == synced_ws or (ws_id and not synced_ws and row_ws_id == ws_id))
        ):
            _clear_comp_workspace(comp)
        row_to_write = company_to_row(
            comp,
            user_id=lead_uid,
            source=str(existing.get("source") or "ui"),
            group_id=existing.get("group_id"),
            group_ids=extract_row_group_ids(existing),
            group_stale_ids=extract_row_stale_group_ids(existing),
        )
        _, upserted = await coverage_db.upsert_coverage_rows(
            lead_uid, [row_to_write], conn=c
        )
        return upserted[0] if upserted else None

    try:
        if conn is not None:
            result = await _run_in_tx(conn)
        else:
            async with coverage_db.get_db_connection() as db_conn:
                async with db_conn.transaction():
                    result = await _run_in_tx(db_conn)
    except Exception as exc:
        if _is_pool_not_open_error(exc):
            return None
        raise

    if result is not None:
        invalidate_user_aliases_cache(lead_uid)
    return result


def _coverage_updated_iso(row: Mapping[str, Any], *, timespec: str = "auto") -> str:
    """UTC updated_at. Ranking keeps full precision; document stamps pass seconds."""
    updated_at = row.get("updated_at")
    if isinstance(updated_at, datetime):
        return updated_at.astimezone(timezone.utc).isoformat(timespec=timespec)
    if isinstance(updated_at, str) and updated_at:
        return updated_at
    return ""


def _latest_coverage_timestamp(rows: Sequence[Mapping[str, Any]]) -> str | None:
    latest: str | None = None
    for row in rows:
        iso = _coverage_updated_iso(row, timespec="seconds")
        if iso and (latest is None or iso > latest):
            latest = iso
    return latest


def _roster_rank_beats(
    challenger: tuple[str, str, str],
    incumbent: tuple[str, str, str],
) -> bool:
    c_tier, c_updated, c_uid = challenger
    i_tier, i_updated, i_uid = incumbent
    c_rank = TIER_ORDER.get(str(c_tier or "").strip().lower(), 99)
    i_rank = TIER_ORDER.get(str(i_tier or "").strip().lower(), 99)
    if c_rank != i_rank:
        return c_rank < i_rank
    if c_updated != i_updated:
        return c_updated > i_updated
    return c_uid < i_uid


def _company_roster_company(row: Mapping[str, Any]) -> dict[str, Any] | None:
    ticker = str(row.get("ticker") or "").strip().upper()
    if not ticker:
        return None
    company = row_to_company(row)
    raw_market = company.get("market")
    market = str(raw_market).strip().upper() if raw_market is not None else ""
    if not market:
        market = infer_market(ticker)
    # Dedicated roster columns only. Member workspace, group ids, user ids,
    # and other extra fields stay on the member row.
    values: dict[str, Any] = {
        "ticker": ticker,
        "name": company.get("name") if company.get("name") is not None else ticker,
        "tier": company.get("tier"),
        "market": market,
        "peer_group": company.get("peer_group") if company.get("peer_group") is not None else "",
        "peers": copy.deepcopy(list(company.get("peers") or [])),
        "aliases": copy.deepcopy(dict(company.get("aliases") or {})),
        "earnings": copy.deepcopy(dict(company.get("earnings") or {})),
    }
    return {key: values[key] for key in DEDICATED_COMPANY_KEYS}


async def get_company_coverage(*, conn: Any = None) -> dict[str, Any]:
    """Union of admin and internal rosters for company execution.

    Takes no caller id. Company, external, blank, unknown, and failed
    identity lookups are omitted. One output row per (ticker, market).
    """
    if not _can_reach_coverage_db(conn):
        return build_coverage_doc([])
    try:
        rows = await coverage_db.list_all_coverage_rows(conn=conn)
    except Exception as exc:
        if _is_pool_not_open_error(exc):
            logger.debug(
                "[DALTON_COVERAGE] DB pool not open in get_company_coverage: %s",
                exc,
            )
            return build_coverage_doc([])
        raise

    # Request-local only. The next company run looks members up again.
    identity_tiers: dict[str, str | None] = {}
    included_rows: list[Mapping[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        # Item 14: shared company coverage excludes radar / unknown tiers
        row_tier = str(row.get("tier") or "").strip().lower()
        if row_tier not in ("core", "watch"):
            continue
        uid = str(row.get("user_id") or "").strip()
        if not uid:
            continue
        if uid not in identity_tiers:
            try:
                raw_tier = await get_identity_tier(uid)
            except Exception as exc:
                logger.warning(
                    "[DALTON_COVERAGE] company coverage identity lookup failed for user_id=%s (%s)",
                    uid,
                    type(exc).__name__,
                )
                identity_tiers[uid] = None
            else:
                identity_tiers[uid] = str(raw_tier or "").strip().lower()
        tier = identity_tiers[uid]
        if is_company_system_user(uid) or tier not in ("admin", "internal"):
            continue
        included_rows.append(row)

    chosen: dict[tuple[str, str], dict[str, Any]] = {}
    ranks: dict[tuple[str, str], tuple[str, str, str]] = {}
    stamped: list[Mapping[str, Any]] = []
    for row in included_rows:
        roster = _company_roster_company(row)
        if roster is None:
            continue
        stamped.append(row)
        pair = (str(roster["ticker"]), str(roster["market"]))
        rank = (
            str(roster.get("tier") or ""),
            # "auto" keeps microseconds and still formats an exact instant
            # the same way, so only a real tie reaches user_id.
            _coverage_updated_iso(row, timespec="auto"),
            str(row.get("user_id") or "").strip(),
        )
        previous = ranks.get(pair)
        # One (ticker, market): core before watch, then later updated_at
        # at full UTC precision, then the smaller user_id. Input order
        # does not matter.
        if previous is None or _roster_rank_beats(rank, previous):
            chosen[pair] = roster
            ranks[pair] = rank

    if not chosen:
        return build_coverage_doc([])

    companies = [chosen[pair] for pair in sorted(chosen)]
    # Included member rows only. Excluded members cannot move as_of.
    latest_ts = _latest_coverage_timestamp(stamped)
    as_of = latest_ts[:10] if latest_ts and len(latest_ts) >= 10 else date.today().isoformat()
    return build_coverage_doc(companies, as_of=as_of, generated_at=latest_ts)


async def get_user_tier(
    user_id: str | None,
    ticker: str,
    *,
    conn: Any = None,
) -> str | None:
    """Return `'core'` or `'watch'` if `ticker` is in `user_id`'s coverage, else `None`."""
    uid = str(user_id or "").strip()
    sym = str(ticker or "").strip().upper()
    if not uid or not sym or not _can_reach_coverage_db(conn):
        return None
    try:
        row = await coverage_db.get_coverage_row(uid, sym, conn=conn)
    except Exception as exc:
        if _is_pool_not_open_error(exc):
            logger.debug("[DALTON_COVERAGE] DB pool not open in get_user_tier(%s, %s): %s", uid, sym, exc)
            return None
        raise
    if row is None:
        return None
    tier = str(row.get("tier") or "").strip().lower()
    return tier if tier in VALID_TIERS else None


def _extract_aliases_from_rows(
    rows: Sequence[Mapping[str, Any]],
    base_aliases: Mapping[str, tuple[str, ...]] | None = None,
) -> dict[str, tuple[str, ...]]:
    merged: dict[str, list[str]] = {
        k: list(v) for k, v in (base_aliases or {}).items()
    }
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        ticker = str(row.get("ticker") or "").strip().upper()
        if not ticker:
            continue
        bucket = merged.setdefault(ticker, [])
        comp_name = str(row.get("name") or "").strip()
        if comp_name and comp_name.upper() != ticker and comp_name not in bucket:
            bucket.append(comp_name)
        aliases_obj = row.get("aliases")
        if isinstance(aliases_obj, Mapping):
            for s_name in aliases_obj.get("search_names") or []:
                s_clean = str(s_name or "").strip()
                if s_clean and s_clean.upper() != ticker and s_clean not in bucket:
                    bucket.append(s_clean)
            for key in ("adr", "earnings_tracker"):
                alt = str(aliases_obj.get(key) or "").strip()
                if alt and alt.upper() != ticker and alt not in bucket:
                    bucket.append(alt)
    return {k: tuple(v) for k, v in merged.items() if v}


async def get_user_aliases(
    user_id: str | None = None,
    *,
    conn: Any = None,
    include_supplemental: bool = True,
) -> dict[str, tuple[str, ...]]:
    """Return ticker -> alias tuple mapping for `user_id`.

    When `user_id` is None/empty (e.g. caller has no owner context), returns the
    union of all users' coverage aliases merged with `SUPPLEMENTAL_TICKER_ALIASES`.
    """
    base: dict[str, tuple[str, ...]] = {}
    if include_supplemental:
        try:
            from src.dalton.coverage.aliases import SUPPLEMENTAL_TICKER_ALIASES

            base = dict(SUPPLEMENTAL_TICKER_ALIASES)
        except Exception:
            base = {}

    if not _can_reach_coverage_db(conn):
        return base

    uid = str(user_id or "").strip()
    try:
        if uid:
            rows = await coverage_db.list_coverage_rows(uid, conn=conn)
        else:
            rows = await coverage_db.list_all_coverage_rows(conn=conn)
    except Exception as exc:
        if _is_pool_not_open_error(exc):
            return base
        logger.warning("[DALTON_COVERAGE] get_user_aliases failed for user=%r: %s", uid or "*", exc)
        return base

    return _extract_aliases_from_rows(rows, base_aliases=base)


def get_user_coverage_sync(user_id: str | None) -> dict[str, Any]:
    """Synchronous wrapper around `get_user_coverage`."""
    if not str(user_id or "").strip() or not _can_reach_coverage_db():
        return build_coverage_doc([])
    try:
        return _run_coro_sync(get_user_coverage(user_id))
    except Exception as exc:
        if not _is_pool_not_open_error(exc):
            logger.warning("[DALTON_COVERAGE] get_user_coverage_sync failed: %s", exc)
        return build_coverage_doc([])


def get_user_tier_sync(user_id: str | None, ticker: str) -> str | None:
    """Synchronous wrapper around `get_user_tier`."""
    if not str(user_id or "").strip() or not str(ticker or "").strip() or not _can_reach_coverage_db():
        return None
    try:
        return _run_coro_sync(get_user_tier(user_id, ticker))
    except Exception as exc:
        if not _is_pool_not_open_error(exc):
            logger.warning("[DALTON_COVERAGE] get_user_tier_sync failed: %s", exc)
        return None


def get_user_aliases_sync(
    user_id: str | None = None,
    *,
    include_supplemental: bool = True,
) -> dict[str, tuple[str, ...]]:
    """Synchronous wrapper around `get_user_aliases`."""
    if not _can_reach_coverage_db():
        if include_supplemental:
            try:
                from src.dalton.coverage.aliases import SUPPLEMENTAL_TICKER_ALIASES

                return dict(SUPPLEMENTAL_TICKER_ALIASES)
            except Exception:
                return {}
        return {}
    try:
        return _run_coro_sync(
            get_user_aliases(user_id, include_supplemental=include_supplemental)
        )
    except Exception as exc:
        if not _is_pool_not_open_error(exc):
            logger.warning("[DALTON_COVERAGE] get_user_aliases_sync failed: %s", exc)
        if include_supplemental:
            try:
                from src.dalton.coverage.aliases import SUPPLEMENTAL_TICKER_ALIASES

                return dict(SUPPLEMENTAL_TICKER_ALIASES)
            except Exception:
                return {}
        return {}


# ---------------------------------------------------------------------------
# Item 3: Render Home/dalton/coverage.yaml from DB & sync to Home sandbox
# ---------------------------------------------------------------------------


async def render_coverage_yaml(user_id: str, *, conn: Any = None) -> str:
    """Render `coverage.yaml` YAML string for `user_id` from `dalton_coverage`."""
    doc = await get_user_coverage(user_id, conn=conn)
    doc.pop("units_unavailable", None)
    try:
        from src.dalton.watchlist.policies import get_user_tier_policies

        policies = await get_user_tier_policies(user_id, conn=conn)
        doc["tier_policies"] = {
            t: p.to_dict() for t, p in policies.items()
        }
        tiers = doc.get("tiers")
        if isinstance(tiers, dict) and "radar" not in tiers:
            from src.dalton.coverage.models import DEFAULT_TIER_MEANINGS

            radar_count = sum(
                1 for c in (doc.get("companies") or [])
                if str(c.get("tier") or "").lower() == "radar"
            )
            tiers["radar"] = {
                "meaning": DEFAULT_TIER_MEANINGS["radar"],
                "count": radar_count,
            }
    except Exception:
        pass
    return dump_coverage_yaml(doc)


async def render_company_coverage_yaml(*, conn: Any = None) -> str:
    """Render the shared Home company-execution coverage scope as YAML (tickers only; no personal tiers/tags/radar)."""
    doc = await get_company_coverage(conn=conn)
    scope_companies = [
        {"ticker": str(c.get("ticker") or "").strip().upper()}
        for c in (doc.get("companies") or [])
        if c.get("ticker")
    ]
    scope_doc: dict[str, Any] = {
        "schema_version": doc.get("schema_version", 1),
        "as_of": doc.get("as_of"),
        "generated_at": doc.get("generated_at"),
        "companies": scope_companies,
    }
    return dump_coverage_yaml(scope_doc)


async def _resolve_home_sandbox_backend(user_id: str, *, conn: Any = None) -> Any:
    """Resolve a `SandboxBackend` for `user_id`'s Home workspace if reachable."""
    from ptc_agent.agent.backends.sandbox import SandboxBackend
    from ptc_agent.core.paths import SandboxLayout
    from src.dalton.auth import resolve_caller_home_workspace_id
    from src.server.database.workspace import get_workspace
    from src.server.services.workspace_manager import WorkspaceManager

    home_ws_id = await resolve_caller_home_workspace_id(user_id)
    workspace_manager = WorkspaceManager.get_instance()
    session = await workspace_manager.get_session_for_workspace(
        str(home_ws_id), user_id=user_id
    )
    if not hasattr(session, "sandbox") or session.sandbox is None:
        raise RuntimeError(f"Sandbox session unavailable for Home workspace {home_ws_id}")
    row = await get_workspace(str(home_ws_id), conn=conn) or {}
    dir_name = row.get("dir_name")
    layout = SandboxLayout(session.sandbox.working_dir).for_workspace(dir_name)
    return SandboxBackend(session.sandbox, layout.workspace)


_HOME_YAML_SYNC_LOCKS: dict[str, asyncio.Lock] = {}


def _get_home_yaml_sync_lock(user_id: str) -> asyncio.Lock:
    lock = _HOME_YAML_SYNC_LOCKS.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _HOME_YAML_SYNC_LOCKS[user_id] = lock
    return lock


@asynccontextmanager
async def _cross_worker_home_yaml_lock(user_id: str):
    """Serialize Home YAML check->write->record across workers via PG session advisory lock.

    Yields the lock-holding connection so callers reuse it for all DB operations inside the
    critical section without checking out a second connection from the same pool.
    If ``pg_advisory_unlock`` fails or returns False, closes/discards the connection rather
    than returning a session that still holds the advisory lock to the pool.
    Falls back to in-process asyncio lock cleanly when DB pool is closed (unit tests).
    """
    import inspect as _inspect

    uid = str(user_id or "").strip()
    async with _get_home_yaml_sync_lock(uid):
        lock_key = f"dalton_home_yaml_sync:{uid}"
        try:
            async with coverage_db.get_db_connection() as lock_conn:
                can_lock = callable(getattr(lock_conn, "cursor", None))
                if not can_lock:
                    yield None
                    return
                try:
                    async with lock_conn.cursor() as cur:
                        await cur.execute(
                            "SELECT pg_advisory_lock(hashtext(%s))",
                            (lock_key,),
                        )
                except Exception as exc:
                    if _is_pool_not_open_error(exc) or not isinstance(exc, Exception):
                        yield None
                        return
                    # Non-PG mock connection in unit tests: fall back to in-process lock
                    if isinstance(exc, (TypeError, AttributeError)):
                        yield None
                        return
                    raise
                try:
                    yield lock_conn
                finally:
                    unlocked = False
                    try:
                        async with lock_conn.cursor() as cur:
                            await cur.execute(
                                "SELECT pg_advisory_unlock(hashtext(%s))",
                                (lock_key,),
                            )
                            fetchone_fn = getattr(cur, "fetchone", None)
                            if callable(fetchone_fn):
                                row = await fetchone_fn()
                                unlocked = bool(row and row[0]) if row is not None else True
                            else:
                                unlocked = True
                    except Exception as unlock_exc:
                        logger.warning(
                            "[DALTON_COVERAGE] pg_advisory_unlock failed for user=%s (%s); discarding connection",
                            uid,
                            type(unlock_exc).__name__,
                        )
                        unlocked = False
                    if not unlocked:
                        # Discard the connection so the pool never reuses a session still holding the advisory lock
                        close_fn = getattr(lock_conn, "close", None)
                        if callable(close_fn):
                            try:
                                close_res = close_fn()
                                if _inspect.isawaitable(close_res):
                                    await close_res
                            except Exception:
                                pass
                return
        except Exception as exc:
            if _is_pool_not_open_error(exc) or isinstance(exc, (TypeError, AttributeError)):
                yield None
                return
            raise


async def sync_user_coverage_to_home(
    user_id: str,
    *,
    yaml_text: str | None = None,
    backend: Any = None,
    rel_path: str = "dalton/coverage.yaml",
    roster_revision: int | None = None,
    lease_check: Any = None,
) -> bool:
    """Cross-worker serialized, revision-guarded write of rendered `coverage.yaml` into `user_id`'s Home sandbox.

    Reuses the advisory-lock connection for all DB reads/writes inside the lock (safe with pool max_size=1).
    When ``lease_check`` is provided, verifies lease ownership after acquiring the YAML lock and again
    immediately before the actual write so an expired worker never overwrites Home YAML.
    Refuses to overwrite Home YAML when ``roster_revision < last_yaml_synced_revision`` (including revision 0).
    Logs and returns False on failure without raising.
    """
    uid = str(user_id or "").strip()
    if not uid:
        return False
    from src.dalton.watchlist.policies import (
        get_user_roster_state,
        record_yaml_synced_revision,
    )

    is_personal_yaml = rel_path == "dalton/coverage.yaml"
    eff_backend = backend
    if eff_backend is None:
        # Resolve Home workspace & sandbox backend BEFORE acquiring the YAML advisory lock
        # so get_or_create_home_workspace / workspace_is_moving / get_session_for_workspace
        # never check out a second DB connection while the lock connection is held (safe for pool max_size=1).
        try:
            eff_backend = await _resolve_home_sandbox_backend(uid)
        except Exception as exc:
            logger.info(
                "[DALTON_COVERAGE] skipped or failed writing Home/%s for user=%s: %s",
                rel_path,
                uid,
                exc,
            )
            return False

    async with _cross_worker_home_yaml_lock(uid) as lock_conn:
        sql_conn = (
            lock_conn
            if (lock_conn is not None and callable(getattr(lock_conn, "cursor", None)))
            else None
        )
        try:
            if lease_check is not None:
                if not await lease_check(sql_conn):
                    logger.info(
                        "[DALTON_COVERAGE] aborting Home/%s publish for user=%s: lease lost after YAML lock",
                        rel_path,
                        uid,
                    )
                    return False

            eff_revision = roster_revision
            if yaml_text is None:
                if is_personal_yaml and eff_revision is None:
                    state_before = await get_user_roster_state(uid, conn=sql_conn)
                    eff_revision = int(state_before.get("roster_revision") or 0)
                rendered = await render_coverage_yaml(uid, conn=sql_conn)
            else:
                rendered = yaml_text

            if is_personal_yaml and eff_revision is not None:
                cur_state = await get_user_roster_state(uid, conn=sql_conn)
                last_synced_rev = int(cur_state.get("last_yaml_synced_revision") or 0)
                if int(eff_revision) < last_synced_rev:
                    logger.info(
                        "[DALTON_COVERAGE] skipping stale Home/%s publish for user=%s (rev=%s < synced=%s)",
                        rel_path,
                        uid,
                        eff_revision,
                        last_synced_rev,
                    )
                    return False

            # Re-verify lease immediately before executing the actual sandbox write
            if lease_check is not None:
                if not await lease_check(sql_conn):
                    logger.info(
                        "[DALTON_COVERAGE] aborting Home/%s publish for user=%s: lease lost before write",
                        rel_path,
                        uid,
                    )
                    return False

            if hasattr(eff_backend, "awrite_text"):
                wrote = await eff_backend.awrite_text(rel_path, rendered)
                if wrote is False:
                    raise RuntimeError(f"awrite_text returned False for {rel_path}")
            elif hasattr(eff_backend, "awrite"):
                await eff_backend.awrite(rel_path, rendered)
            elif hasattr(eff_backend, "write"):
                eff_backend.write(rel_path, rendered)
            else:
                raise RuntimeError("Unsupported sandbox backend interface")

            if is_personal_yaml and eff_revision is not None:
                await record_yaml_synced_revision(uid, int(eff_revision), conn=sql_conn)
            return True
        except Exception as exc:
            logger.info(
                "[DALTON_COVERAGE] skipped or failed writing Home/%s for user=%s: %s",
                rel_path,
                uid,
                exc,
            )
            return False


# ---------------------------------------------------------------------------
# Item 5: Auto-create per-user `dalton-earnings-calendar` Home automation
# ---------------------------------------------------------------------------


async def ensure_user_earnings_calendar_automation(user_id: str) -> dict[str, Any]:
    """Idempotently create `dalton-earnings-calendar` in `user_id`'s Home (Sat 09:00 Asia/Shanghai).

    If `dalton-earnings-calendar` already exists for `user_id`, does not recreate or overwrite it.
    """
    uid = str(user_id or "").strip()
    if not uid:
        return {"ok": False, "error": "missing_user_id"}
    try:
        from src.dalton.autonomy.schedule import (
            build_global_director_specs,
            list_all_user_automations,
            schedule_dalton_automation_helper,
        )

        existing_rows = await list_all_user_automations(
            uid,
            name_prefix="dalton-earnings-calendar",
        )
        existing = next(
            (
                r
                for r in existing_rows
                if str(r.get("name") or "").strip().lower() == "dalton-earnings-calendar"
            ),
            None,
        )
        if existing is not None:
            return {
                "ok": True,
                "action": "exists",
                "automation_id": str(existing.get("automation_id") or ""),
                "name": "dalton-earnings-calendar",
            }

        specs = build_global_director_specs(timezone_name="Asia/Shanghai")
        cal_spec = next(
            (s for s in specs if s.get("name") == "dalton-earnings-calendar"),
            None,
        )
        if cal_spec is None:
            cal_spec = {
                "name": "dalton-earnings-calendar",
                "description": "Dalton 覆盖池财报日历周度刷新并排期 T-3 / T+0 / T+1",
                "trigger_type": "cron",
                "cron_expression": "0 9 * * 6",
                "timezone": "Asia/Shanghai",
                "workspace_id": "home",
                "thread_strategy": "new",
                "instruction": (
                    "请按 `.agents/skills/dalton-earnings-calendar/SKILL.md` 扫描覆盖池未来 21 天的财报披露日，"
                    "维护 `dalton/earnings-calendar.json` 台账，并为即将披露的 Core 公司排期 T-3 / T0 / T+1 任务。"
                    "收尾先调用 `dalton_publish_earnings_calendar` 发布台账镜像、"
                    "用 `dalton_resolve_signals(probe=\"calendar\", ...)` 关闭本周日历唤醒信号，"
                    "再写推送稿完成两轮语言审查，最后用 `dalton_check_done(workflow=\"dalton-earnings-calendar\", ...)` 核对通过后汇报完成。"
                ),
                "metadata": {
                    "dalton_managed": True,
                    "dalton_kind": "calendar",
                },
            }
        else:
            cal_spec = {**cal_spec, "timezone": "Asia/Shanghai", "workspace_id": "home"}

        return await schedule_dalton_automation_helper(
            "dalton-earnings-calendar",
            cal_spec,
            user_id=uid,
            workspace_id="home",
            role="chief_of_staff",
        )
    except Exception as exc:
        logger.warning(
            "[DALTON_COVERAGE] failed ensuring dalton-earnings-calendar automation for user=%s: %s",
            uid,
            exc,
        )
        return {"ok": False, "error": str(exc)}


# ---------------------------------------------------------------------------
# Item 4: Ticker validation (FMP profile / researchdata quote) & Screener groups
# ---------------------------------------------------------------------------


def _map_exchange_or_country_to_market(
    ticker: str,
    *,
    exchange: str | None = None,
    country: str | None = None,
) -> str:
    sym = str(ticker or "").strip().upper()
    if sym.endswith(".HK"):
        return "HK"
    if sym.endswith((".SS", ".SZ", ".SH")):
        return "CN"
    ex = str(exchange or "").strip().upper()
    ct = str(country or "").strip().upper()
    if ex in ("HKSE", "HKEX", "HKG") or ct == "HK":
        return "HK"
    if ex in ("SHH", "SHZ", "SSE", "SZSE") or ct == "CN":
        return "CN"
    return infer_market(sym)


def _is_ticker_not_found_exception(exc: BaseException) -> bool:
    if isinstance(exc, KeyError):
        return True
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "404",
            "not found",
            "quote not found",
            "no data found",
            "no fundamentals",
            "delisted",
            "no timezone",
            "currenttradingperiod",
            "may be delisted",
        )
    )


def _extract_http_status(exc: BaseException) -> int | None:
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None) or getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status
    msg = str(exc)
    for code in (401, 402, 403, 404, 429, 500, 502, 503, 504):
        if str(code) in msg:
            return code
    return None


# Do NOT treat KeyError or 404 text inside fast_info access as MarketDataUnavailable:
# live yfinance returns HTTP 404 and raises KeyError('currentTradingPeriod') on fast_info.exchange
# for non-existent symbols (e.g. ZZZQQX), which is the genuine "ticker not found" signal.
def _safe_fast_info_get(fi: Any, *keys: str) -> Any:
    if fi is None:
        return None
    for key in keys:
        try:
            val: Any = None
            if hasattr(fi, "get"):
                val = fi.get(key)
            elif hasattr(fi, "__getitem__"):
                val = fi[key]
            if val is None and not isinstance(fi, Mapping) and hasattr(fi, key):
                val = getattr(fi, key)
        except (KeyError, AttributeError):
            continue
        except MarketDataUnavailable:
            raise
        except Exception as exc:
            if _is_ticker_not_found_exception(exc):
                continue
            raise MarketDataUnavailable(
                "yfinance",
                f"{type(exc).__name__} while reading fast_info.{key}",
                status_code=_extract_http_status(exc),
            ) from exc
        if val is not None:
            return val
    return None


def _lookup_via_yfinance_sync(ticker: str) -> dict[str, Any] | None:
    """Synchronous ticker validation and enrichment via `yfinance.Ticker`."""
    from market_protocol import display_spelling
    from src.data_client.yfinance.yahoo import yahoo_ticker

    sym = str(ticker or "").strip().upper()
    if not sym:
        return None

    try:
        tk = yahoo_ticker(sym)
    except MarketDataUnavailable:
        raise
    except Exception as exc:
        raise MarketDataUnavailable(
            "yfinance",
            f"{type(exc).__name__} while initializing ticker {sym}",
            status_code=_extract_http_status(exc),
        ) from exc

    try:
        raw_info = tk.info
    except MarketDataUnavailable:
        raise
    except Exception as exc:
        raise MarketDataUnavailable(
            "yfinance",
            f"{type(exc).__name__} while looking up {sym}",
            status_code=_extract_http_status(exc),
        ) from exc

    if not isinstance(raw_info, Mapping):
        raise MarketDataUnavailable(
            "yfinance",
            f"Incomplete yfinance info payload for {sym}",
        )
    info: Mapping[str, Any] = raw_info

    try:
        fi = getattr(tk, "fast_info", None)
    except MarketDataUnavailable:
        raise
    except Exception as exc:
        raise MarketDataUnavailable(
            "yfinance",
            f"{type(exc).__name__} while reading fast_info for {sym}",
            status_code=_extract_http_status(exc),
        ) from exc

    quote_type = str(info.get("quoteType") or "").strip().upper()
    raw_exchange = str(
        info.get("exchange")
        or _safe_fast_info_get(fi, "exchange")
        or ""
    ).strip().upper()
    exchange = "" if raw_exchange in {"NONE", "N/A", "NULL"} else raw_exchange

    if quote_type == "NONE" and not exchange:
        return None

    name = str(
        info.get("longName")
        or info.get("shortName")
        or info.get("displayName")
        or ""
    ).strip()
    price = (
        info.get("regularMarketPrice")
        or info.get("currentPrice")
        or info.get("previousClose")
        or _safe_fast_info_get(
            fi,
            "lastPrice",
            "last_price",
            "regularMarketPreviousClose",
            "regular_market_previous_close",
            "previousClose",
            "previous_close",
        )
    )
    market_cap = info.get("marketCap") or _safe_fast_info_get(
        fi, "marketCap", "market_cap"
    )

    has_valid_price = (
        isinstance(price, (int, float))
        and not isinstance(price, bool)
        and price > 0
    )
    has_valid_market_cap = (
        isinstance(market_cap, (int, float))
        and not isinstance(market_cap, bool)
        and market_cap > 0
    )
    has_valid_fast_info = bool(exchange) and has_valid_price
    has_identity = (
        has_valid_fast_info
        or (
            quote_type in ("EQUITY", "ETF", "INDEX", "MUTUALFUND")
            and (bool(name) or has_valid_price or has_valid_market_cap)
            and (bool(exchange) or bool(name))
        )
        or (bool(name) and (bool(exchange) or has_valid_price or has_valid_market_cap))
    )
    if not has_identity:
        has_nonempty_info = any(
            k != "quoteType" and v is not None and str(v).strip() != ""
            for k, v in info.items()
        )
        if quote_type in ("", "NONE") and not exchange and not has_nonempty_info:
            return None
        raise MarketDataUnavailable(
            "yfinance",
            f"Incomplete yfinance structure for {sym}",
        )

    canon_sym = display_spelling(str(info.get("symbol") or sym)).strip().upper() or sym
    country = str(info.get("country") or "").strip()
    sector = str(info.get("sector") or "").strip()
    industry = str(info.get("industry") or "").strip()
    market = _map_exchange_or_country_to_market(
        canon_sym, exchange=exchange, country=country
    )
    return {
        "ticker": sym,
        "name": name or sym,
        "market": market,
        "sector": sector,
        "industry": industry,
        "exchange": exchange,
        "market_cap": market_cap,
        "source_provider": "yfinance",
    }


async def _lookup_via_yfinance(ticker: str) -> dict[str, Any] | None:
    """Look up `ticker` via `yfinance.Ticker.info` / `fast_info`."""
    return await asyncio.to_thread(_lookup_via_yfinance_sync, ticker)


async def _lookup_via_fmp_profile(ticker: str) -> dict[str, Any] | None:
    """Optional FMP profile supplement when `FMP_API_KEY` is configured. Never logs or returns the key."""
    from src.data_client.fmp import get_fmp_client
    from src.data_client.fmp.fmp_client import resolve_fmp_api_key

    if not resolve_fmp_api_key():
        return None

    try:
        client = await get_fmp_client()
    except ValueError:
        return None

    try:
        rows = await client.get_profile(ticker)
        if isinstance(rows, list):
            if not rows:
                return None
            first = rows[0]
            if isinstance(first, Mapping) and (
                first.get("symbol") or first.get("companyName") or first.get("name")
            ):
                sym = str(first.get("symbol") or ticker).strip().upper()
                name = str(
                    first.get("companyName") or first.get("name") or sym
                ).strip()
                exchange = str(
                    first.get("exchangeShortName") or first.get("exchange") or ""
                ).strip()
                country = str(first.get("country") or "").strip()
                sector = str(first.get("sector") or "").strip()
                industry = str(first.get("industry") or "").strip()
                market = _map_exchange_or_country_to_market(
                    sym, exchange=exchange, country=country
                )
                return {
                    "ticker": sym,
                    "name": name,
                    "market": market,
                    "sector": sector,
                    "industry": industry,
                    "exchange": exchange,
                    "market_cap": first.get("mktCap") or first.get("marketCap"),
                    "source_provider": "fmp",
                }
        raise MarketDataUnavailable(
            "fmp",
            f"Incomplete FMP profile response for {ticker}",
        )
    except MarketDataUnavailable:
        raise
    except Exception as exc:
        raise MarketDataUnavailable(
            "fmp",
            f"{type(exc).__name__} while looking up {ticker}",
            status_code=_extract_http_status(exc),
        ) from exc


async def validate_and_enrich_ticker(ticker: str) -> dict[str, Any] | None:
    """Validate that `ticker` exists (yfinance primary, FMP optional supplement) and return enriched metadata.

    Raises `MarketDataUnavailable` (`CoverageDataSourceError`) if market data sources fail due to
    provider/network errors, rather than silently treating a broken data source as "ticker not found".
    """
    sym = str(ticker or "").strip().upper()
    if not sym:
        return None

    yf_error: MarketDataUnavailable | None = None
    hit: dict[str, Any] | None = None
    try:
        hit = await _lookup_via_yfinance(sym)
    except MarketDataUnavailable as exc:
        yf_error = exc
        logger.warning(
            "[DALTON_COVERAGE] yfinance lookup failed for %s (%s), checking FMP fallback",
            sym,
            exc.reason,
        )

    from src.data_client.fmp.fmp_client import resolve_fmp_api_key

    if hit is not None:
        if (not hit.get("name") or hit.get("name") == sym or not hit.get("sector")) and resolve_fmp_api_key():
            try:
                fmp_supp = await _lookup_via_fmp_profile(sym)
            except MarketDataUnavailable as exc:
                logger.debug(
                    "[DALTON_COVERAGE] FMP supplement unavailable for %s (%s)",
                    sym,
                    exc.reason,
                )
                fmp_supp = None
            if fmp_supp is not None:
                if not hit.get("name") or hit.get("name") == sym:
                    hit["name"] = fmp_supp.get("name") or hit["name"]
                if not hit.get("sector") and fmp_supp.get("sector"):
                    hit["sector"] = fmp_supp["sector"]
                if not hit.get("industry") and fmp_supp.get("industry"):
                    hit["industry"] = fmp_supp["industry"]
        return hit

    if resolve_fmp_api_key():
        try:
            fmp_hit = await _lookup_via_fmp_profile(sym)
            if fmp_hit is not None:
                return fmp_hit
        except MarketDataUnavailable as fmp_exc:
            if yf_error is not None:
                raise fmp_exc from yf_error
            raise

    if yf_error is not None:
        raise yf_error
    return None


async def validate_and_enrich_tickers(
    tickers: Sequence[str],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Validate a sequence of tickers, returning `(valid_enriched_list, not_found_tickers)`."""
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in tickers:
        sym = str(raw or "").strip().upper()
        if sym and sym not in seen:
            seen.add(sym)
            cleaned.append(sym)

    valid: list[dict[str, Any]] = []
    not_found: list[str] = []
    for sym in cleaned:
        info = await validate_and_enrich_ticker(sym)
        if info is not None:
            valid.append(info)
        else:
            not_found.append(sym)
    return valid, not_found


async def _user_workspace_tickers(user_id: str) -> dict[str, str]:
    """Return `{TICKER_UPPER: workspace_id}` for all non-deleted workspaces owned by `user_id`."""
    uid = str(user_id or "").strip()
    if not uid:
        return {}
    try:
        from src.server.database import workspace as ws_db

        rows, _ = await ws_db.get_workspaces_for_user(
            user_id=uid,
            limit=None,
            include_deleted=False,
            include_home=False,
        )
        out: dict[str, str] = {}
        for r in rows or []:
            if not isinstance(r, Mapping):
                continue
            row_uid = str(r.get("user_id") or "").strip()
            if row_uid and row_uid != uid:
                continue
            if str(r.get("status") or "").lower() == "deleted":
                continue
            name = str(r.get("name") or "").strip().upper()
            ws_id = str(r.get("workspace_id") or "").strip()
            if name and name != "HOME" and ws_id and name not in out:
                out[name] = ws_id
        return out
    except Exception:
        return {}


async def list_user_coverage_summary(user_id: str) -> dict[str, Any]:
    """List the user's coverage (grouped by tier), rule groups, and nearest upcoming earnings dates."""
    uid = str(user_id or "").strip()
    rows = await coverage_db.list_coverage_rows(uid)
    groups = await coverage_db.list_coverage_groups(uid)
    mirror_row = await coverage_db.get_earnings_calendar_mirror(uid)

    group_label_by_id = {
        str(g["group_id"]): str(g.get("label") or g["group_id"])
        for g in groups
        if g.get("group_id")
    }
    companies: list[dict[str, Any]] = []
    core_list: list[dict[str, Any]] = []
    watch_list: list[dict[str, Any]] = []
    radar_list: list[dict[str, Any]] = []
    stale_list: list[dict[str, Any]] = []

    for r in rows:
        comp = row_to_company(r)
        gids = extract_row_group_ids(r)
        stale_gids = [
            g for g in extract_row_stale_group_ids(r) if not gids or g in gids
        ]
        stale_groups = [
            {"group_id": g, "label": group_label_by_id.get(g, g)}
            for g in stale_gids
        ]
        stale_group_labels = [sg["label"] for sg in stale_groups]
        comp_with_meta = {
            **comp,
            "tags": list(r.get("tags") or comp.get("tags") or []),
            "sort_order": int(r.get("sort_order") or 0),
            "is_pinned": bool(r.get("is_pinned", False)),
            "is_private": bool(r.get("is_private", False)),
            "task_overrides": r.get("task_overrides"),
            "source": r.get("source"),
            "group_id": r.get("group_id") or (gids[0] if gids else None),
            "group_ids": gids,
            "group_stale_ids": stale_gids,
            "stale_groups": stale_groups,
            "stale_group_labels": stale_group_labels,
            "group_stale": len(stale_gids) > 0,
        }
        companies.append(comp_with_meta)

    units_unavailable = await _overlay_canonical_unit_workspaces(
        uid, companies, raw_rows=rows
    )
    for comp_with_meta in companies:
        ws_obj = comp_with_meta.get("workspace")
        ws_id_val = (
            str(ws_obj.get("workspace_id") or "").strip() or None
            if isinstance(ws_obj, Mapping)
            else None
        )
        comp_with_meta["workspace_id"] = ws_id_val
        c_tier = str(comp_with_meta.get("tier") or "").strip().lower()
        if c_tier == "core":
            core_list.append(comp_with_meta)
        elif c_tier == "radar":
            radar_list.append(comp_with_meta)
        else:
            watch_list.append(comp_with_meta)
        if comp_with_meta["group_stale"]:
            stale_list.append(comp_with_meta)

    upcoming_earnings: list[dict[str, Any]] = []
    today_iso = date.today().isoformat()
    if mirror_row and isinstance(mirror_row.get("ledger"), Mapping):
        entries = mirror_row["ledger"].get("entries")
        if isinstance(entries, Mapping):
            for sym, ent in entries.items():
                if not isinstance(ent, Mapping):
                    continue
                eff_date = str(ent.get("date") or ent.get("tentative_date") or "").strip()
                if eff_date and eff_date >= today_iso:
                    upcoming_earnings.append(
                        {
                            "ticker": str(sym).upper(),
                            "name": ent.get("name") or str(sym).upper(),
                            "date": eff_date,
                            "status": ent.get("status") or "pending",
                            "date_status": ent.get("date_status")
                            or ("confirmed" if ent.get("date") else "estimated"),
                            "timing": ent.get("timing") or "unknown",
                            "tier": str(ent.get("tier") or "watch").lower(),
                            "quarter": ent.get("quarter"),
                        }
                    )
            upcoming_earnings.sort(key=lambda x: (str(x.get("date") or ""), str(x.get("ticker") or "")))

    summary_out: dict[str, Any] = {
        "ok": True,
        "user_id": uid,
        "counts": {
            "core": len(core_list),
            "watch": len(watch_list),
            "radar": len(radar_list),
            "total": len(companies),
            "stale": len(stale_list),
            "groups": len(groups),
        },
        "core": core_list,
        "watch": watch_list,
        "radar": radar_list,
        "stale": stale_list,
        "stale_tickers": [c["ticker"] for c in stale_list],
        "companies": companies,
        "groups": groups,
        "upcoming_earnings": upcoming_earnings[:20],
        "mirror_published_at": (
            mirror_row["published_at"].isoformat()
            if mirror_row and isinstance(mirror_row.get("published_at"), datetime)
            else (mirror_row or {}).get("published_at")
        ),
    }
    if units_unavailable:
        summary_out["units_unavailable"] = True
    return summary_out


def _build_upsert_rows_from_existing(
    *,
    uid: str,
    valid_items: Sequence[Mapping[str, Any]],
    existing_rows: Mapping[str, Mapping[str, Any]],
    ws_by_ticker: Mapping[str, str],
    norm_tier: str,
    norm_source: str,
    group_id: str | None,
    valid_group_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    rows_to_upsert: list[dict[str, Any]] = []
    gid_clean = str(group_id).strip() if group_id else None
    for item in valid_items:
        sym = str(item["ticker"]).strip().upper()
        existing = existing_rows.get(sym)
        if existing is not None:
            comp = row_to_company(existing)
            preserve_row_internal_extra(comp, existing)
            prev_gids = [
                g
                for g in extract_row_group_ids(existing)
                if valid_group_ids is None or g in valid_group_ids
            ]
            merged_gids = list(prev_gids)
            if gid_clean and gid_clean not in merged_gids:
                merged_gids.append(gid_clean)
            prev_stale_gids = [
                g
                for g in extract_row_stale_group_ids(existing)
                if (valid_group_ids is None or g in valid_group_ids) and g in merged_gids
            ]
            if norm_source == "group" and gid_clean:
                merged_stale_gids = [g for g in prev_stale_gids if g != gid_clean]
            else:
                merged_stale_gids = list(prev_stale_gids)
            existing_primary = str(existing.get("group_id") or "").strip() or None
            if existing_primary and valid_group_ids is not None and existing_primary not in valid_group_ids:
                existing_primary = None
            if norm_source == "group":
                eff_source = str(existing.get("source") or "chat")
                eff_group_id = existing_primary or (merged_gids[0] if merged_gids else gid_clean)
            else:
                comp["tier"] = norm_tier
                eff_source = norm_source
                eff_group_id = gid_clean or existing_primary or (merged_gids[0] if merged_gids else None)
            if item.get("name") and (not comp.get("name") or comp.get("name") == sym):
                comp["name"] = str(item["name"])
            if item.get("market") and not comp.get("market"):
                comp["market"] = str(item["market"])
            matched_ws_id = str(ws_by_ticker.get(sym) or "").strip() or None
            if matched_ws_id:
                ws_obj = (
                    dict(comp["workspace"])
                    if isinstance(comp.get("workspace"), Mapping)
                    else {"name": sym}
                )
                if not str(ws_obj.get("workspace_id") or "").strip():
                    ws_obj["name"] = str(ws_obj.get("name") or sym)
                    ws_obj["status"] = "active"
                    ws_obj["workspace_id"] = matched_ws_id
                    comp["workspace"] = ws_obj
            comp.pop("group_stale", None)
            comp.pop("group_stale_ids", None)
        else:
            peer_grp = str(item.get("industry") or item.get("sector") or "").strip()
            matched_ws_id = str(ws_by_ticker.get(sym) or "").strip() or None
            comp = make_new_company_dict(
                sym,
                name=str(item.get("name") or sym),
                tier=norm_tier,
                market=str(item.get("market") or infer_market(sym)),
                peer_group=peer_grp,
                has_active_workspace=bool(matched_ws_id),
                workspace_id=matched_ws_id,
            )
            eff_source = norm_source
            eff_group_id = gid_clean
            merged_gids = [gid_clean] if gid_clean else []
            merged_stale_gids = []
        rows_to_upsert.append(
            company_to_row(
                comp,
                user_id=uid,
                source=eff_source,
                group_id=eff_group_id,
                group_ids=merged_gids,
                group_stale_ids=merged_stale_gids,
            )
        )
    return rows_to_upsert


async def add_user_coverage_tickers(
    user_id: str,
    tickers: Sequence[str],
    *,
    tier: str = "watch",
    source: str = "chat",
    group_id: str | None = None,
    prevalidated: Mapping[str, Mapping[str, Any]] | None = None,
    conn: Any = None,
    ensure_automation: bool = True,
    sync_home: bool = True,
    snapshot_id: str | None = None,
) -> dict[str, Any]:
    """Validate and add tickers to `user_id`'s coverage roster.

    Unresolvable tickers are returned in `not_found` and never written.
    Reading existing rows and upserting happen inside the same transaction and
    per-user advisory lock so manual tier/source cannot be overwritten by a group.
    Whenever the user's coverage is mutated and non-empty, idempotently ensures
    their `dalton-earnings-calendar` Home automation exists.
    """
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("user_id is required")
    norm_tier = normalize_tier(tier, default="watch")
    norm_source = normalize_source(source, default="chat")

    if conn is None and group_id is None:
        from src.dalton.watchlist.service import WatchlistMutationService

        res = await WatchlistMutationService().execute_mutation(
            uid,
            action="add",
            snapshot_id=snapshot_id,
            tickers=list(tickers),
            tier=norm_tier,
            source=norm_source,
            prevalidated=prevalidated,
            sync_home=sync_home,
        )
        added_companies = list(res.get("added") or [])
        units_unavailable = (
            await _overlay_canonical_unit_workspaces(uid, added_companies)
            if added_companies
            else False
        )
        if units_unavailable:
            res["units_unavailable"] = True
        return res

    if prevalidated is not None:
        valid_items: list[dict[str, Any]] = []
        not_found: list[str] = []
        seen: set[str] = set()
        for raw in tickers:
            sym = str(raw or "").strip().upper()
            if not sym or sym in seen:
                continue
            seen.add(sym)
            if sym in prevalidated:
                info = dict(prevalidated[sym])
                info["ticker"] = sym
                valid_items.append(info)
            else:
                not_found.append(sym)
    else:
        valid_items, not_found = await validate_and_enrich_tickers(tickers)

    if not valid_items:
        return {
            "ok": len(not_found) == 0,
            "added": [],
            "not_found": not_found,
            "tier": norm_tier,
            "automation_created": False,
            "home_synced": False,
        }

    ws_by_ticker = await _user_workspace_tickers(uid)

    async def _locked_read_and_upsert(c: Any) -> tuple[int, list[dict[str, Any]]]:
        await coverage_db.acquire_coverage_advisory_lock(c, uid)
        existing_groups = await coverage_db.list_coverage_groups(uid, conn=c)
        valid_group_ids = {
            str(g["group_id"]).strip()
            for g in existing_groups
            if g.get("group_id")
        }
        if group_id:
            valid_group_ids.add(str(group_id).strip())
        existing_rows = {
            str(r["ticker"]).upper(): r
            for r in await coverage_db.list_coverage_rows(uid, conn=c)
        }
        rows_to_upsert = _build_upsert_rows_from_existing(
            uid=uid,
            valid_items=valid_items,
            existing_rows=existing_rows,
            ws_by_ticker=ws_by_ticker,
            norm_tier=norm_tier,
            norm_source=norm_source,
            group_id=group_id,
            valid_group_ids=valid_group_ids,
        )
        return await coverage_db.upsert_coverage_rows(uid, rows_to_upsert, conn=c)

    if conn is not None:
        _prev_count, upserted = await _locked_read_and_upsert(conn)
    else:
        async with coverage_db.get_db_connection() as db_conn:
            async with db_conn.transaction():
                _prev_count, upserted = await _locked_read_and_upsert(db_conn)

    invalidate_user_aliases_cache(uid)
    automation_res: dict[str, Any] = {}
    if ensure_automation and len(upserted) > 0:
        automation_res = await ensure_user_earnings_calendar_automation(uid)

    home_synced = await sync_user_coverage_to_home(uid) if sync_home else False
    added_companies = [row_to_company(r) for r in upserted]
    units_unavailable = await _overlay_canonical_unit_workspaces(
        uid, added_companies, raw_rows=upserted, conn=conn
    )

    add_out: dict[str, Any] = {
        "ok": True,
        "added": added_companies,
        "added_tickers": [c["ticker"] for c in added_companies],
        "not_found": not_found,
        "tier": norm_tier,
        "automation": automation_res or None,
        "automation_created": automation_res.get("action") == "created",
        "home_synced": home_synced,
    }
    if units_unavailable:
        add_out["units_unavailable"] = True
    return add_out


async def remove_user_coverage_tickers(
    user_id: str,
    tickers: Sequence[str],
    *,
    snapshot_id: str | None = None,
) -> dict[str, Any]:
    """Remove tickers from `user_id`'s coverage roster via WatchlistMutationService (same-tx Outbox + reconciler)."""
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("user_id is required")
    cleaned = [str(t or "").strip().upper() for t in tickers if str(t or "").strip()]
    if not cleaned:
        return {
            "ok": True,
            "removed": [],
            "removed_tickers": [],
            "not_found": [],
            "workspaces_preserved": [],
            "notice": None,
            "workspace_notice": None,
            "home_synced": False,
        }

    from src.dalton.watchlist.service import WatchlistMutationService

    return await WatchlistMutationService().execute_mutation(
        uid,
        action="remove",
        tickers=cleaned,
        snapshot_id=snapshot_id,
    )


async def set_user_coverage_tier(
    user_id: str,
    tickers: Sequence[str],
    tier: str,
) -> dict[str, Any]:
    """Update `tier` (`'core'` or `'watch'`) for existing tickers in `user_id`'s coverage."""
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("user_id is required")
    norm_tier = normalize_tier(tier, default="watch")
    cleaned = [str(t or "").strip().upper() for t in tickers if str(t or "").strip()]
    if not cleaned:
        return {"ok": True, "updated": [], "updated_tickers": [], "not_found": [], "tier": norm_tier, "home_synced": False}

    updated_rows = await coverage_db.update_coverage_tier(uid, cleaned, norm_tier)
    invalidate_user_aliases_cache(uid)
    updated_tickers = [str(r["ticker"]) for r in updated_rows]
    missing_tickers = [t for t in cleaned if t not in set(updated_tickers)]
    if updated_rows:
        await ensure_user_earnings_calendar_automation(uid)
    home_synced = await sync_user_coverage_to_home(uid)

    return {
        "ok": True,
        "updated": updated_tickers,
        "updated_tickers": updated_tickers,
        "missing_tickers": missing_tickers,
        "not_found": missing_tickers,
        "tier": norm_tier,
        "home_synced": home_synced,
    }


# ---------------------------------------------------------------------------
# Item 4 & 5: Screener Rule Groups (preview, add, remove, quarterly resolve)
# ---------------------------------------------------------------------------


_EXCHANGE_TO_YF_CODES: dict[str, tuple[str, ...]] = {
    "NASDAQ": ("NMS", "NGM", "NCM"),
    "NYSE": ("NYQ",),
    "AMEX": ("ASE",),
    "US": US_MAINBOARD_EXCHANGES,
    "HKEX": ("HKG",),
    "HKSE": ("HKG",),
    "HK": ("HKG",),
    "SSE": ("SHH",),
    "SZSE": ("SHZ",),
}

_COUNTRY_TO_YF_REGION: dict[str, str] = {
    "US": "us",
    "USA": "us",
    "UNITED STATES": "us",
    "HK": "hk",
    "HKG": "hk",
    "HONG KONG": "hk",
    "CN": "cn",
    "CHN": "cn",
    "CHINA": "cn",
}


def _normalize_company_stem(name: str) -> str:
    import re

    lowered = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", str(name or "").lower()).strip()
    if not lowered:
        return ""
    stop = {
        "inc",
        "incorporated",
        "corp",
        "corporation",
        "ltd",
        "limited",
        "plc",
        "co",
        "company",
        "holdings",
        "holding",
        "group",
        "adr",
        "ads",
        "ag",
        "nv",
        "sa",
        "se",
        "the",
    }
    tokens = [t for t in lowered.split() if t not in stop]
    return " ".join(tokens)


def _is_otc_or_non_mainboard_row(row: Mapping[str, Any]) -> bool:
    ex = str(row.get("exchange") or row.get("exchangeShortName") or "").strip().upper()
    if ex in OTC_EXCHANGES:
        return True
    if ex and ex not in MAINBOARD_EXCHANGES:
        return True
    qtype = str(row.get("quoteType") or "").strip().upper()
    if qtype and qtype != "EQUITY":
        return True
    return False


def _filter_mainboard_screener_rows(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Keep only mainboard equity listings and remove OTC / duplicate secondary tickers."""
    from market_protocol import display_spelling

    filtered: list[dict[str, Any]] = []
    seen_symbols: set[str] = set()
    seen_stems: set[str] = set()

    for raw in rows:
        if not isinstance(raw, Mapping):
            continue
        if _is_otc_or_non_mainboard_row(raw):
            continue
        raw_sym = str(raw.get("symbol") or raw.get("ticker") or "").strip()
        if not raw_sym:
            continue
        sym = display_spelling(raw_sym).strip().upper()
        if not sym or sym in seen_symbols:
            continue
        ex = str(raw.get("exchange") or raw.get("exchangeShortName") or "").strip().upper()
        # Reject unlabelled 5-letter F/Y OTC tickers on US venues
        if "." not in sym and len(sym) == 5 and sym.endswith(("F", "Y")) and not ex:
            continue

        name = str(
            raw.get("companyName")
            or raw.get("longName")
            or raw.get("shortName")
            or raw.get("name")
            or sym
        ).strip()
        stem = _normalize_company_stem(name)
        if stem and len(stem) >= 3 and stem in seen_stems:
            continue

        seen_symbols.add(sym)
        if stem and len(stem) >= 3:
            seen_stems.add(stem)

        item = dict(raw)
        item["symbol"] = sym
        item["companyName"] = name
        if ex:
            item["exchange"] = ex
        filtered.append(item)

    return filtered


def _build_yf_equity_query(criteria: Mapping[str, Any]) -> tuple[Any, int]:
    """Build `(EquityQuery, limit)` from `criteria`, restricting to mainboard exchanges."""
    from yfinance.screener.query import EquityQuery

    nodes: list[Any] = []
    country_raw = str(criteria.get("country") or criteria.get("market") or "US").strip().upper()
    region = _COUNTRY_TO_YF_REGION.get(country_raw, country_raw.lower() or "us")
    nodes.append(EquityQuery("EQ", ["region", region]))

    exchange_raw = str(criteria.get("exchange") or "").strip().upper()
    if exchange_raw:
        mapped_ex = list(_EXCHANGE_TO_YF_CODES.get(exchange_raw, (exchange_raw,)))
        ex_codes = [c for c in mapped_ex if c and c not in OTC_EXCHANGES]
    elif region == "us":
        ex_codes = list(US_MAINBOARD_EXCHANGES)
    elif region == "hk":
        ex_codes = ["HKG"]
    elif region == "cn":
        ex_codes = ["SHH", "SHZ"]
    else:
        ex_codes = []

    if len(ex_codes) == 1:
        nodes.append(EquityQuery("EQ", ["exchange", ex_codes[0]]))
    elif len(ex_codes) > 1:
        nodes.append(EquityQuery("IS-IN", ["exchange", *ex_codes]))

    sector = str(criteria.get("sector") or "").strip()
    if sector:
        nodes.append(EquityQuery("EQ", ["sector", sector]))

    industry = str(criteria.get("industry") or "").strip()
    if industry:
        nodes.append(EquityQuery("EQ", ["industry", industry]))

    mc_min = (
        criteria.get("market_cap_min")
        if criteria.get("market_cap_min") is not None
        else criteria.get("market_cap_more_than", criteria.get("marketCapMoreThan"))
    )
    if mc_min is not None:
        nodes.append(EquityQuery("GT", ["intradaymarketcap", float(mc_min)]))

    mc_max = (
        criteria.get("market_cap_max")
        if criteria.get("market_cap_max") is not None
        else criteria.get("market_cap_lower_than", criteria.get("marketCapLowerThan"))
    )
    if mc_max is not None:
        nodes.append(EquityQuery("LT", ["intradaymarketcap", float(mc_max)]))

    limit_val = criteria.get("limit")
    limit = min(max(int(limit_val) if limit_val is not None else 50, 1), 250)

    query = nodes[0] if len(nodes) == 1 else EquityQuery("AND", nodes)
    return query, limit


def _fetch_yf_screener_rows_sync(criteria: Mapping[str, Any]) -> list[dict[str, Any]]:
    from market_protocol import display_spelling
    from yfinance.screener.screener import screen as yf_screen

    try:
        query, limit = _build_yf_equity_query(criteria)
        result = yf_screen(
            query,
            size=limit,
            sortField="intradaymarketcap",
            sortAsc=False,
        )
    except MarketDataUnavailable:
        raise
    except Exception as exc:
        raise MarketDataUnavailable(
            "yfinance",
            f"{type(exc).__name__} in yf.screen",
            status_code=_extract_http_status(exc),
        ) from exc

    if not isinstance(result, Mapping):
        raise MarketDataUnavailable(
            "yfinance",
            f"Malformed yf.screen response (expected mapping, got {type(result).__name__})",
        )
    quotes = result.get("quotes")
    if not isinstance(quotes, list):
        raise MarketDataUnavailable(
            "yfinance",
            f"Malformed yf.screen quotes payload (expected list, got {type(quotes).__name__})",
        )
    raw_rows: list[dict[str, Any]] = []
    for q in quotes:
        if not isinstance(q, Mapping):
            continue
        sym = display_spelling(str(q.get("symbol") or "")).strip().upper()
        if not sym:
            continue
        raw_rows.append(
            {
                "symbol": sym,
                "companyName": str(
                    q.get("longName") or q.get("shortName") or q.get("displayName") or sym
                ).strip(),
                "exchange": str(q.get("exchange") or "").strip().upper(),
                "exchangeShortName": str(q.get("exchange") or "").strip().upper(),
                "quoteType": str(q.get("quoteType") or "EQUITY").strip().upper(),
                "country": str(q.get("region") or criteria.get("country") or "").strip().upper(),
                "sector": str(q.get("sector") or q.get("sectorDisp") or criteria.get("sector") or "").strip(),
                "industry": str(q.get("industry") or q.get("industryDisp") or criteria.get("industry") or "").strip(),
                "marketCap": q.get("marketCap") or q.get("intradaymarketcap"),
            }
        )
    return _filter_mainboard_screener_rows(raw_rows)


async def _fetch_yf_screener_rows(criteria: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Resolve `criteria` via `yf.screen(EquityQuery(...))` keeping only mainboard listings."""
    return await asyncio.to_thread(_fetch_yf_screener_rows_sync, criteria)


def _build_fmp_screener_filters(criteria: Mapping[str, Any]) -> dict[str, Any]:
    """Translate group `criteria` into `FMPClient.get_company_screener` filter kwargs."""
    filters: dict[str, Any] = {}
    if criteria.get("country"):
        filters["country"] = str(criteria["country"]).strip()
    if criteria.get("exchange"):
        filters["exchange"] = str(criteria["exchange"]).strip()
    if criteria.get("sector"):
        filters["sector"] = str(criteria["sector"]).strip()
    if criteria.get("industry"):
        filters["industry"] = str(criteria["industry"]).strip()

    mc_min = (
        criteria.get("market_cap_min")
        if criteria.get("market_cap_min") is not None
        else criteria.get("market_cap_more_than", criteria.get("marketCapMoreThan"))
    )
    if mc_min is not None:
        filters["marketCapMoreThan"] = float(mc_min)

    mc_max = (
        criteria.get("market_cap_max")
        if criteria.get("market_cap_max") is not None
        else criteria.get("market_cap_lower_than", criteria.get("marketCapLowerThan"))
    )
    if mc_max is not None:
        filters["marketCapLowerThan"] = float(mc_max)

    limit_val = criteria.get("limit")
    filters["limit"] = int(limit_val) if limit_val is not None else 50
    filters["isEtf"] = bool(criteria.get("is_etf", criteria.get("isEtf", False)))
    filters["isFund"] = bool(criteria.get("is_fund", criteria.get("isFund", False)))
    filters["isActivelyTrading"] = bool(
        criteria.get("is_actively_trading", criteria.get("isActivelyTrading", True))
    )
    return filters


async def _fetch_fmp_screener_rows(filters: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Invoke `FMPClient.get_company_screener` using the shared deployment-managed FMP client."""
    from src.data_client.fmp import get_fmp_client
    from src.data_client.fmp.fmp_client import resolve_fmp_api_key

    if not resolve_fmp_api_key():
        raise MarketDataUnavailable("fmp", "FMP_API_KEY is not configured")

    try:
        client = await get_fmp_client()
    except ValueError as exc:
        raise MarketDataUnavailable("fmp", "FMP_API_KEY is not configured") from exc

    try:
        raw_res = await client.get_company_screener(**dict(filters))
        if not isinstance(raw_res, list):
            raise MarketDataUnavailable(
                "fmp",
                f"Malformed FMP company-screener response (expected list, got {type(raw_res).__name__})",
            )
        return _filter_mainboard_screener_rows(
            [dict(r) for r in raw_res if isinstance(r, Mapping)]
        )
    except MarketDataUnavailable:
        raise
    except Exception as exc:
        raise MarketDataUnavailable(
            "fmp",
            f"{type(exc).__name__} in company-screener",
            status_code=_extract_http_status(exc),
        ) from exc


async def _fetch_screener_rows(criteria: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Resolve screener rows with `yfinance` (`yf.screen(EquityQuery)`) as primary and FMP as supplement."""
    try:
        rows = await _fetch_yf_screener_rows(criteria)
        return _filter_mainboard_screener_rows(rows)
    except MarketDataUnavailable as yf_exc:
        from src.data_client.fmp.fmp_client import resolve_fmp_api_key

        if resolve_fmp_api_key():
            try:
                filters = _build_fmp_screener_filters(criteria)
                return await _fetch_fmp_screener_rows(filters)
            except MarketDataUnavailable as fmp_exc:
                logger.warning(
                    "[DALTON_COVERAGE] FMP screener fallback also failed (%s)",
                    type(fmp_exc).__name__,
                )
                raise fmp_exc from yf_exc
            except Exception as fmp_exc:
                logger.warning(
                    "[DALTON_COVERAGE] FMP screener fallback also failed (%s)",
                    type(fmp_exc).__name__,
                )
        raise yf_exc


async def preview_coverage_group(
    label: str,
    criteria: Mapping[str, Any],
) -> dict[str, Any]:
    """Resolve `criteria` via `yf.screen(EquityQuery(...))` without writing to DB."""
    if not isinstance(criteria, Mapping):
        raise ValueError("criteria must be a JSON object")

    filters = _build_fmp_screener_filters(criteria)
    include_raw = criteria.get("include") or []
    exclude_raw = criteria.get("exclude") or []
    include_tickers = [
        str(t).strip().upper()
        for t in (include_raw if isinstance(include_raw, (list, tuple)) else [include_raw])
        if str(t).strip()
    ]
    exclude_set = {
        str(t).strip().upper()
        for t in (exclude_raw if isinstance(exclude_raw, (list, tuple)) else [exclude_raw])
        if str(t).strip()
    }

    screener_rows: list[dict[str, Any]] = []
    has_screener_filters = any(
        k in filters
        for k in (
            "country",
            "exchange",
            "sector",
            "industry",
            "marketCapMoreThan",
            "marketCapLowerThan",
        )
    )
    if has_screener_filters or not include_tickers:
        screener_rows = await _fetch_screener_rows(criteria)

    by_symbol: dict[str, dict[str, Any]] = {}
    for row in _filter_mainboard_screener_rows(screener_rows):
        sym = str(row.get("symbol") or row.get("ticker") or "").strip().upper()
        if not sym or sym in exclude_set or sym in by_symbol:
            continue
        name = str(row.get("companyName") or row.get("name") or sym).strip()
        exchange = str(row.get("exchangeShortName") or row.get("exchange") or "").strip()
        country = str(row.get("country") or "").strip()
        market = _map_exchange_or_country_to_market(sym, exchange=exchange, country=country)
        by_symbol[sym] = {
            "ticker": sym,
            "name": name,
            "market": market,
            "sector": str(row.get("sector") or "").strip(),
            "industry": str(row.get("industry") or "").strip(),
            "market_cap": row.get("marketCap"),
        }

    rejected_tickers: list[str] = []
    for inc_sym in include_tickers:
        if inc_sym in exclude_set or inc_sym in by_symbol:
            continue
        enriched = await validate_and_enrich_ticker(inc_sym)
        if enriched is not None:
            by_symbol[inc_sym] = enriched
        elif inc_sym not in rejected_tickers:
            rejected_tickers.append(inc_sym)

    companies = list(by_symbol.values())
    return {
        "ok": True,
        "preview_only": True,
        "label": str(label or "").strip(),
        "criteria": dict(criteria),
        "count": len(companies),
        "tickers": [c["ticker"] for c in companies],
        "companies": companies,
        "not_found": rejected_tickers,
        "rejected": rejected_tickers,
    }


async def add_coverage_group(
    user_id: str,
    *,
    label: str,
    criteria: Mapping[str, Any],
    default_tier: str = "watch",
    auto_refresh: bool = True,
    snapshot_id: str | None = None,
) -> dict[str, Any]:
    """Create a coverage rule group via WatchlistMutationService (same-tx Outbox + reconciler)."""
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("user_id is required")
    clean_label = str(label or "").strip()
    if not clean_label:
        raise ValueError("label is required")
    norm_tier = normalize_tier(default_tier, default="watch")

    from src.dalton.watchlist.service import WatchlistMutationService

    return await WatchlistMutationService().execute_mutation(
        uid,
        action="add_group",
        snapshot_id=snapshot_id,
        label=clean_label,
        criteria=criteria,
        default_tier=norm_tier,
        auto_refresh=auto_refresh,
    )


async def remove_coverage_group(
    user_id: str,
    group_id: str,
    *,
    snapshot_id: str | None = None,
) -> dict[str, Any]:
    """Delete a coverage group via WatchlistMutationService (same-tx Outbox + reconciler)."""
    uid = str(user_id or "").strip()
    gid = str(group_id or "").strip()
    if not uid or not gid:
        raise ValueError("user_id and group_id are required")

    from src.dalton.watchlist.service import WatchlistMutationService

    return await WatchlistMutationService().execute_mutation(
        uid,
        action="remove_group",
        snapshot_id=snapshot_id,
        group_id=gid,
    )


async def resolve_coverage_group(
    user_id: str,
    group_id: str,
    *,
    now: datetime | None = None,
    sync_home: bool = True,
    snapshot_id: str | None = None,
    allow_internal: bool = True,
) -> dict[str, Any]:
    """Re-resolve an existing coverage group via the unified WatchlistMutationService action."""
    uid = str(user_id or "").strip()
    gid = str(group_id or "").strip()
    if not uid or not gid:
        raise ValueError("user_id and group_id are required")

    from src.dalton.watchlist.service import WatchlistMutationService

    return await WatchlistMutationService().execute_mutation(
        uid,
        action="resolve_group",
        group_id=gid,
        snapshot_id=snapshot_id,
        allow_internal=allow_internal,
        now=now,
        sync_home=sync_home,
    )


def _is_group_due_for_refresh(
    group_row: Mapping[str, Any],
    *,
    now: datetime,
    threshold_days: int = GROUP_REFRESH_INTERVAL_DAYS,
) -> bool:
    if not group_row.get("auto_refresh", True):
        return False
    last_raw = group_row.get("last_resolved_at")
    if last_raw is None:
        return True
    if isinstance(last_raw, datetime):
        last_dt = last_raw if last_raw.tzinfo is not None else last_raw.replace(tzinfo=timezone.utc)
    elif isinstance(last_raw, str) and last_raw.strip():
        try:
            parsed = datetime.fromisoformat(last_raw.strip().replace("Z", "+00:00"))
            last_dt = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
        except Exception:
            return True
    else:
        return True
    return (now - last_dt) > timedelta(days=threshold_days)


async def refresh_due_coverage_groups_for_preflight(
    user_id: str,
    *,
    now: datetime | None = None,
    sync_home: bool = False,
) -> dict[str, Any]:
    """Zero-token quarterly refresh of `auto_refresh=True` coverage groups (>85 days since `last_resolved_at`)."""
    uid = str(user_id or "").strip()
    if not uid:
        return {
            "refreshed_groups": [],
            "failed_groups": [],
            "added_tickers": [],
            "stale_tickers": [],
            "summary_lines": [],
            "summary_text": "",
        }

    now_utc = now or datetime.now(timezone.utc)
    try:
        groups = await coverage_db.list_coverage_groups(uid)
    except Exception as exc:
        if not _is_pool_not_open_error(exc):
            logger.warning("[DALTON_COVERAGE] failed listing groups in preflight for %s: %s", uid, exc)
        return {
            "refreshed_groups": [],
            "failed_groups": [],
            "added_tickers": [],
            "stale_tickers": [],
            "summary_lines": [],
            "summary_text": "",
        }

    refreshed_groups: list[dict[str, Any]] = []
    failed_groups: list[dict[str, Any]] = []
    all_added: list[str] = []
    all_stale: list[str] = []
    summary_lines: list[str] = []

    for grp in groups:
        if not _is_group_due_for_refresh(grp, now=now_utc):
            continue
        gid = str(grp["group_id"])
        label = str(grp.get("label") or gid)
        try:
            res = await resolve_coverage_group(uid, gid, now=now_utc, sync_home=sync_home)
            if res.get("status") == "group_deleted":
                continue
            added = list(res.get("added_tickers") or [])
            stale = list(res.get("stale_tickers") or [])
            all_added.extend(added)
            all_stale.extend(stale)
            refreshed_groups.append(
                {
                    "group_id": gid,
                    "label": label,
                    "added_tickers": added,
                    "stale_tickers": stale,
                }
            )
            parts: list[str] = []
            if added:
                parts.append(f"新纳入 {', '.join(added)}")
            if stale:
                parts.append(f"不再符合条件（已标 group_stale，未自动删除）{', '.join(stale)}")
            if not parts:
                parts.append("成分无变动")
            summary_lines.append(f"规则组「{label}」季度重解析：{'；'.join(parts)}")
        except Exception as exc:
            logger.warning(
                "[DALTON_COVERAGE] quarterly group refresh failed for user=%s group=%s: %s",
                uid,
                gid,
                exc,
            )
            failed_groups.append(
                {
                    "group_id": gid,
                    "label": label,
                    "error": str(exc),
                }
            )
            summary_lines.append(
                f"规则组「{label}」季度重解析失败（数据源暂不可用），下次自动重试"
            )

    return {
        "refreshed_groups": refreshed_groups,
        "failed_groups": failed_groups,
        "added_tickers": all_added,
        "stale_tickers": all_stale,
        "summary_lines": summary_lines,
        "summary_text": "\n".join(summary_lines),
    }


# ---------------------------------------------------------------------------
# Item 5, 6, 7: Earnings Calendar Mirror publish & date-range query
# ---------------------------------------------------------------------------


async def publish_user_earnings_calendar_mirror(
    user_id: str,
    ledger: Mapping[str, Any],
    *,
    raw_bytes_len: int | None = None,
) -> dict[str, Any]:
    """Validate and store `earnings-calendar.json` into `dalton_earnings_calendar_mirror`."""
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("user_id is required")
    validated = validate_earnings_calendar_ledger(ledger, raw_bytes_len=raw_bytes_len)
    row = await coverage_db.upsert_earnings_calendar_mirror(uid, validated)
    pub_at = row.get("published_at")
    return {
        "ok": True,
        "user_id": uid,
        "entries_count": len(validated.get("entries") or {}),
        "reported_count": len(validated.get("reported") or []),
        "published_at": pub_at.isoformat() if isinstance(pub_at, datetime) else pub_at,
    }


async def query_user_earnings_calendar(
    user_id: str,
    *,
    from_date: str | None = None,
    to_date: str | None = None,
) -> dict[str, Any]:
    """Return mirrored earnings calendar entries for `user_id` falling within `[from_date, to_date]`."""
    uid = str(user_id or "").strip()
    if not uid:
        return {"data": [], "count": 0, "published_at": None, "mirror_empty": True}

    start_iso = str(from_date or "").strip()[:10] or None
    end_iso = str(to_date or "").strip()[:10] or None
    if start_iso:
        date.fromisoformat(start_iso)
    if end_iso:
        date.fromisoformat(end_iso)

    mirror_row = await coverage_db.get_earnings_calendar_mirror(uid)
    if mirror_row is None or not isinstance(mirror_row.get("ledger"), Mapping):
        return {"data": [], "count": 0, "published_at": None, "mirror_empty": True}

    cov_rows = await coverage_db.list_coverage_rows(uid)
    cov_by_ticker = {str(r["ticker"]).upper(): r for r in cov_rows}

    ledger = mirror_row["ledger"]
    entries = ledger.get("entries") if isinstance(ledger.get("entries"), Mapping) else {}
    reported = ledger.get("reported") if isinstance(ledger.get("reported"), list) else []

    items: list[dict[str, Any]] = []
    seen_ticker_date: set[tuple[str, str]] = set()

    def _in_window(d_str: str) -> bool:
        if not d_str or len(d_str) < 10:
            return False
        d_prefix = d_str[:10]
        if start_iso and d_prefix < start_iso:
            return False
        if end_iso and d_prefix > end_iso:
            return False
        return True

    for raw_sym, ent in entries.items():
        if not isinstance(ent, Mapping):
            continue
        sym = str(raw_sym or "").strip().upper()
        eff_date = str(ent.get("date") or ent.get("tentative_date") or "").strip()[:10]
        if not _in_window(eff_date):
            continue
        status_raw = str(ent.get("status") or "pending").strip().lower()
        date_status_raw = str(
            ent.get("date_status")
            or ("confirmed" if ent.get("date") and status_raw == "confirmed" else "estimated")
        ).strip().lower()
        if status_raw == "reported":
            display_status = "reported"
        elif status_raw == "confirmed" and date_status_raw == "confirmed":
            display_status = "confirmed"
        else:
            display_status = "pending"

        cov_row = cov_by_ticker.get(sym) or {}
        tier = str(ent.get("tier") or cov_row.get("tier") or "watch").strip().lower()
        name = str(ent.get("name") or cov_row.get("name") or sym).strip()
        timing = str(ent.get("timing") or "unknown").strip().upper()
        if timing not in ("BMO", "AMC"):
            timing = "unknown"

        seen_ticker_date.add((sym, eff_date))
        items.append(
            {
                "symbol": sym,
                "ticker": sym,
                "name": name,
                "date": eff_date,
                "status": display_status,
                "date_status": date_status_raw,
                "tier": tier,
                "timing": timing,
                "quarter": ent.get("quarter"),
                "release_time_et": ent.get("release_time_et"),
                "call_time_et": ent.get("call_time_et"),
                "source_url": ent.get("source_url"),
                "source_type": ent.get("source_type"),
            }
        )

    for rep in reported:
        if not isinstance(rep, Mapping):
            continue
        sym = str(rep.get("ticker") or rep.get("symbol") or "").strip().upper()
        rep_date = str(rep.get("date") or "").strip()[:10]
        if not sym or not _in_window(rep_date) or (sym, rep_date) in seen_ticker_date:
            continue
        cov_row = cov_by_ticker.get(sym) or {}
        tier = str(rep.get("tier") or cov_row.get("tier") or "watch").strip().lower()
        name = str(rep.get("name") or cov_row.get("name") or sym).strip()
        timing = str(rep.get("timing") or "unknown").strip().upper()
        if timing not in ("BMO", "AMC"):
            timing = "unknown"
        seen_ticker_date.add((sym, rep_date))
        items.append(
            {
                "symbol": sym,
                "ticker": sym,
                "name": name,
                "date": rep_date,
                "status": "reported",
                "date_status": "confirmed",
                "tier": tier,
                "timing": timing,
                "quarter": rep.get("quarter"),
                "release_time_et": rep.get("release_time_et"),
                "call_time_et": rep.get("call_time_et"),
                "source_url": rep.get("source_url"),
                "source_type": rep.get("source_type"),
            }
        )

    items.sort(
        key=lambda x: (
            str(x["date"]),
            TIER_ORDER.get(str(x.get("tier") or "").lower(), 3),
            str(x["symbol"]),
        )
    )
    pub_at = mirror_row.get("published_at")
    return {
        "data": items,
        "count": len(items),
        "published_at": pub_at.isoformat() if isinstance(pub_at, datetime) else pub_at,
        "mirror_empty": False,
    }


# ---------------------------------------------------------------------------
# Item 1: Seed user coverage from coverage.yaml (profile-aware default roster)
# ---------------------------------------------------------------------------


def _is_default_coverage_yaml(path: Path) -> bool:
    try:
        return path.resolve() == DEFAULT_COVERAGE_YAML.resolve()
    except OSError:
        return False


def load_default_coverage_companies(yaml_path: Path | None = None) -> list[dict[str, Any]]:
    """Return the built-in default coverage company list for the active profile.

    - In Standalone Core profile (``is_core_profile()``), returns an empty list
      without reading ``config/dalton/coverage.yaml`` so customers start with a
      clean coverage roster.
    - In Everflow profile, parses ``yaml_path`` (defaulting to
      ``config/dalton/coverage.yaml``).
    """
    if is_core_profile():
        return []
    target = yaml_path or DEFAULT_COVERAGE_YAML
    if not target.is_file():
        return []
    doc = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    companies = doc.get("companies") or []
    return [dict(c) for c in companies if isinstance(c, Mapping)]


def get_default_coverage_doc(yaml_path: Path | None = None) -> dict[str, Any]:
    """Return the built-in default coverage document (empty in Core profile)."""
    return build_coverage_doc(load_default_coverage_companies(yaml_path))


async def seed_user_coverage_from_yaml(
    user_id: str,
    yaml_path: Path | None = None,
    *,
    apply: bool = False,
    conn: Any = None,
) -> dict[str, Any]:
    """Seed `dalton_coverage` for `user_id` from a `coverage.yaml` file.

    - In Standalone Core profile, omitting ``yaml_path`` or pointing at the
      built-in Everflow ``config/dalton/coverage.yaml`` returns an empty roster
      without reading or seeding Everflow's 105-company list.
    - When `apply=False` (default dry-run), only parses and validates rows and returns counts.
    - When `apply=True`, upserts all rows in a single transaction under per-user advisory lock
      and asserts that the written row count matches the YAML company count.
    """
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("user_id is required")
    target_path = yaml_path or DEFAULT_COVERAGE_YAML
    if is_core_profile() and (yaml_path is None or _is_default_coverage_yaml(target_path)):
        return {
            "ok": True,
            "mode": "applied" if apply else "dry_run",
            "user_id": uid,
            "source_file": "",
            "planned_count": 0,
            "core_count": 0,
            "watch_count": 0,
            "written_count": 0,
            "skipped_reason": "core_profile_empty_default_coverage",
        }
    if not target_path.is_file():
        raise FileNotFoundError(f"Coverage YAML file not found: {target_path}")

    doc = yaml.safe_load(target_path.read_text(encoding="utf-8")) or {}
    companies = doc.get("companies") or []
    if not isinstance(companies, list):
        raise ValueError(f"Invalid 'companies' list in {target_path}")
    yaml_path = target_path

    rows: list[dict[str, Any]] = []
    seen_tickers: set[str] = set()
    for idx, comp in enumerate(companies):
        if not isinstance(comp, Mapping):
            raise ValueError(
                f"Invalid company entry at index {idx} in {yaml_path}: expected mapping"
            )
        raw_ticker = str(comp.get("ticker") or "").strip().upper()
        if not raw_ticker:
            raise ValueError(
                f"Invalid company entry at index {idx} in {yaml_path}: missing ticker"
            )
        if raw_ticker in seen_tickers:
            raise ValueError(
                f"Duplicate ticker {raw_ticker!r} at index {idx} in {yaml_path}"
            )
        seen_tickers.add(raw_ticker)
        rows.append(company_to_row(comp, user_id=uid, source="seed"))

    core_count = sum(1 for r in rows if r["tier"] == "core")
    watch_count = sum(1 for r in rows if r["tier"] == "watch")
    radar_count = sum(1 for r in rows if r["tier"] == "radar")

    if not apply:
        return {
            "ok": True,
            "mode": "dry_run",
            "user_id": uid,
            "source_file": str(yaml_path),
            "planned_count": len(rows),
            "core_count": core_count,
            "watch_count": watch_count,
            "radar_count": radar_count,
            "written_count": 0,
        }

    expected_count = len(companies)

    async def _seed_in_tx(tx_conn: Any) -> tuple[int, list[dict[str, Any]]]:
        p_cnt, ups = await coverage_db.upsert_coverage_rows(
            uid,
            rows,
            conn=tx_conn,
            expected_unique_count=expected_count,
        )
        if len(ups) != expected_count:
            raise AssertionError(
                f"Written row count ({len(ups)}) does not match YAML company count ({expected_count})"
            )
        return p_cnt, ups

    if conn is not None:
        async with conn.transaction():
            _prev_count, upserted = await _seed_in_tx(conn)
    else:
        async with coverage_db.get_db_connection() as db_conn:
            async with db_conn.transaction():
                _prev_count, upserted = await _seed_in_tx(db_conn)

    invalidate_user_aliases_cache(uid)
    automation_res: dict[str, Any] = {}
    if len(upserted) > 0:
        automation_res = await ensure_user_earnings_calendar_automation(uid)

    home_synced = await sync_user_coverage_to_home(uid)
    return {
        "ok": True,
        "mode": "applied",
        "user_id": uid,
        "source_file": str(yaml_path),
        "planned_count": len(rows),
        "core_count": core_count,
        "watch_count": watch_count,
        "radar_count": radar_count,
        "written_count": len(upserted),
        "automation": automation_res or None,
        "home_synced": home_synced,
    }
