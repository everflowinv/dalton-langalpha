"""FastAPI router for Personal Watchlist (`/api/v1/dalton/watchlist/*`, CORE_CAPABILITY)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from src.dalton.company_identity import reject_company_system_auth
from src.dalton.coverage import CoverageDataSourceError, list_user_coverage_summary
from src.dalton.settings import get_dalton_settings
from src.dalton.watchlist.custom_columns import (
    CUSTOM_REF_PREFIX,
    CustomColumnNotFoundError,
    CustomColumnValidationError,
    create_custom_column,
    delete_custom_column,
    list_custom_columns,
    update_custom_column,
)
from src.dalton.watchlist.metrics import WatchlistMetricsService
from src.dalton.watchlist.policies import (
    DEFAULT_TIER_POLICIES,
    get_tier_policy_presets,
    get_user_tier_policies,
    list_unfinished_reconcile_jobs,
)
from src.dalton.watchlist.reconciler import TierPolicyReconciler
from src.dalton.watchlist.service import (
    WatchlistMutationService,
    WatchlistScopeChangedError,
)
from src.dalton.watchlist.table_state import TABLE_COLUMN_ALIASES, VALID_TIER_FILTERS
from src.dalton.watchlist.views import (
    WatchlistViewNotFoundError,
    WatchlistViewValidationError,
    create_watchlist_view,
    delete_watchlist_view,
    list_watchlist_views,
    render_watchlist_csv_with_stats,
    update_watchlist_view,
)
from src.server.utils.api import CurrentUserId, handle_api_exceptions

logger = logging.getLogger(__name__)


def _require_dalton_enabled() -> None:
    if not get_dalton_settings().enabled:
        raise HTTPException(status_code=404, detail="Dalton mode disabled")


router = APIRouter(
    prefix="/api/v1/dalton/watchlist",
    tags=["Dalton Watchlist"],
    dependencies=[Depends(_require_dalton_enabled)],
)


class WatchlistPreviewRequest(BaseModel):
    action: str
    tickers: list[str] | str | None = None
    tier: str | None = None
    policy: dict[str, Any] | None = None
    label: str | None = None
    criteria: dict[str, Any] | None = None
    default_tier: str | None = None
    auto_refresh: bool = True
    group_id: str | None = None
    tags: list[str] | None = None
    override_user_pause: bool = False


class WatchlistMutateRequest(BaseModel):
    action: str
    snapshot_id: str | None = None
    tickers: list[str] | str | None = None
    tier: str | None = None
    policy: dict[str, Any] | None = None
    expected_policy_version: int | None = None
    expected_roster_hash: str | None = None
    label: str | None = None
    criteria: dict[str, Any] | None = None
    default_tier: str | None = None
    auto_refresh: bool | None = None
    group_id: str | None = None
    tags: list[str] | None = None
    override_user_pause: bool | None = None


class TierPolicyPreviewRequest(BaseModel):
    tier: str
    action: str = "set_tier_policy"
    policy: dict[str, Any] | None = None
    watch_enabled: bool | None = None
    watch_cron: str | None = None
    delta_enabled: bool | None = None
    delta_cron: str | None = None
    delta_timezone: str | None = None
    move_enabled: bool | None = None
    move_threshold_pct: float | None = None
    earnings_stages: list[str] | None = None
    override_user_pause: bool = False


class TierPolicyCommitRequest(BaseModel):
    snapshot_id: str
    expected_policy_version: int | None = None
    expected_roster_hash: str | None = None
    override_user_pause: bool | None = None


def _extract_tier_policy_patch(body: TierPolicyPreviewRequest) -> dict[str, Any]:
    patch: dict[str, Any] = dict(body.policy or {})
    for field in (
        "watch_enabled",
        "watch_cron",
        "delta_enabled",
        "delta_cron",
        "delta_timezone",
        "move_enabled",
        "move_threshold_pct",
        "earnings_stages",
    ):
        val = getattr(body, field, None)
        if val is not None:
            patch[field] = val
    return patch


class WatchlistReconcileRequest(BaseModel):
    job_id: str | None = Field(default=None, description="Optional single outbox job UUID to retry")
    sync_home: bool = True


class CustomColumnCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str
    label: str
    formula_spec: dict[str, Any]
    description: str | None = None
    format_type: str = "number"
    decimals: int = 2


class CustomColumnUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str | None = None
    description: str | None = None
    format_type: str | None = None
    decimals: int | None = None
    formula_spec: dict[str, Any] | None = None


class WatchlistViewCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    columns: list[str]
    view_state: dict[str, Any] | None = None
    is_default: bool = False


class WatchlistViewUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    columns: list[str] | None = None
    view_state: dict[str, Any] | None = None
    is_default: bool | None = None


@router.get("")
@handle_api_exceptions("get personal watchlist", logger)
async def get_watchlist_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    uid = str(user_id).strip()
    reject_company_system_auth(uid)
    summary = await list_user_coverage_summary(uid)
    policies = await get_user_tier_policies(uid)
    try:
        unfinished_jobs = await list_unfinished_reconcile_jobs(uid)
    except Exception:
        unfinished_jobs = []
    try:
        custom_cols = await list_custom_columns(uid)
    except Exception:
        custom_cols = []
    return {
        **summary,
        "tier_policies": {t: p.to_dict() for t, p in policies.items()},
        "custom_columns": custom_cols,
        "pending_reconcile_count": len(unfinished_jobs),
    }


@router.get("/metrics")
@handle_api_exceptions("get personal watchlist metrics", logger)
async def get_watchlist_metrics_endpoint(
    user_id: CurrentUserId,
    symbols: str | None = Query(default=None, description="Optional comma-separated ticker filter"),
    include_custom_columns: bool = Query(
        default=True,
        description="Whether to evaluate and include the caller's personal custom columns",
    ),
    custom_columns: str | None = Query(
        default=None,
        description="Optional comma-separated custom column slugs to evaluate",
    ),
) -> dict[str, Any]:
    uid = str(user_id).strip()
    reject_company_system_auth(uid)
    sym_list = (
        [s.strip().upper() for s in symbols.split(",") if s.strip()]
        if symbols
        else None
    )
    slug_list = (
        [s.strip() for s in custom_columns.split(",") if s.strip()]
        if custom_columns
        else None
    )
    return await WatchlistMetricsService().get_metrics_for_user(
        uid,
        symbols=sym_list,
        include_custom_columns=include_custom_columns,
        custom_column_slugs=slug_list,
    )


@router.get("/custom-columns")
@handle_api_exceptions("list personal watchlist custom columns", logger)
async def list_watchlist_custom_columns_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    uid = str(user_id).strip()
    reject_company_system_auth(uid)
    cols = await list_custom_columns(uid)
    return {
        "ok": True,
        "user_id": uid,
        "columns": cols,
        "count": len(cols),
    }


@router.post("/custom-columns")
@handle_api_exceptions("create personal watchlist custom column", logger)
async def create_watchlist_custom_column_endpoint(
    body: CustomColumnCreateRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    uid = str(user_id).strip()
    reject_company_system_auth(uid)
    try:
        col = await create_custom_column(
            uid,
            slug=body.slug,
            label=body.label,
            formula_spec=body.formula_spec,
            description=body.description,
            format_type=body.format_type,
            decimals=body.decimals,
        )
    except CustomColumnValidationError as exc:
        status_code = 409 if exc.code == "duplicate_slug" else 400
        raise HTTPException(
            status_code=status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    return {"ok": True, "column": col}


@router.patch("/custom-columns/{column_id}")
@handle_api_exceptions("update personal watchlist custom column", logger)
async def update_watchlist_custom_column_endpoint(
    column_id: str,
    body: CustomColumnUpdateRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    uid = str(user_id).strip()
    reject_company_system_auth(uid)
    try:
        col = await update_custom_column(
            uid,
            column_id,
            label=body.label,
            description=body.description,
            description_set="description" in body.model_fields_set,
            format_type=body.format_type,
            decimals=body.decimals,
            formula_spec=body.formula_spec,
        )
    except CustomColumnNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    except CustomColumnValidationError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    return {"ok": True, "column": col}


@router.delete("/custom-columns/{column_id}")
@handle_api_exceptions("delete personal watchlist custom column", logger)
async def delete_watchlist_custom_column_endpoint(
    column_id: str,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    uid = str(user_id).strip()
    reject_company_system_auth(uid)
    try:
        return await delete_custom_column(uid, column_id)
    except CustomColumnNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    except CustomColumnValidationError as exc:
        status_code = 409 if exc.code == "column_in_use" else 400
        raise HTTPException(
            status_code=status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc


@router.get("/views")
@handle_api_exceptions("list personal watchlist view presets", logger)
async def list_watchlist_views_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    uid = str(user_id).strip()
    reject_company_system_auth(uid)
    views = await list_watchlist_views(uid)
    return {
        "ok": True,
        "user_id": uid,
        "views": views,
        "count": len(views),
    }


@router.post("/views")
@handle_api_exceptions("create personal watchlist view preset", logger)
async def create_watchlist_view_endpoint(
    body: WatchlistViewCreateRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    uid = str(user_id).strip()
    reject_company_system_auth(uid)
    try:
        view = await create_watchlist_view(
            uid,
            name=body.name,
            columns=body.columns,
            view_state=body.view_state,
            is_default=body.is_default,
        )
    except WatchlistViewValidationError as exc:
        status_code = 409 if exc.code == "duplicate_name" else 400
        raise HTTPException(
            status_code=status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    return {"ok": True, "view": view}


@router.patch("/views/{view_id}")
@handle_api_exceptions("update personal watchlist view preset", logger)
async def update_watchlist_view_endpoint(
    view_id: str,
    body: WatchlistViewUpdateRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    uid = str(user_id).strip()
    reject_company_system_auth(uid)
    try:
        view = await update_watchlist_view(
            uid,
            view_id,
            name=body.name,
            columns=body.columns,
            view_state=body.view_state,
            is_default=body.is_default,
        )
    except WatchlistViewNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    except WatchlistViewValidationError as exc:
        status_code = 409 if exc.code == "duplicate_name" else 400
        raise HTTPException(
            status_code=status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    return {"ok": True, "view": view}


@router.delete("/views/{view_id}")
@handle_api_exceptions("delete personal watchlist view preset", logger)
async def delete_watchlist_view_endpoint(
    view_id: str,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    uid = str(user_id).strip()
    reject_company_system_auth(uid)
    try:
        return await delete_watchlist_view(uid, view_id)
    except WatchlistViewNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail={"code": exc.code, "message": exc.message},
        ) from exc


EXPORT_MAX_WAIT_SECONDS = 5.0
EXPORT_POLL_INTERVAL_SECONDS = 0.5
_EXPORT_VALUATION_COLS = frozenset({"pe_fy1", "pe_fy2", "eps_growth_fy2"})
_EXPORT_STATIC_COLS = frozenset({"symbol_name", "tier", "peer_group", "tags"})


def _merge_export_pending_list(
    prev_list: list[str],
    next_list: list[str],
    polled_set: set[str],
) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for sym in prev_list:
        up = str(sym).strip().upper()
        if up and up not in polled_set and up not in seen:
            seen.add(up)
            merged.append(up)
    for sym in next_list:
        up = str(sym).strip().upper()
        if up and up not in seen:
            seen.add(up)
            merged.append(up)
    return merged


def _merge_export_metrics_subset(
    base: dict[str, Any],
    subset: Mapping[str, Any],
    polled_symbols: list[str],
) -> dict[str, Any]:
    polled_set = {s.upper() for s in polled_symbols}
    merged_items: dict[str, dict[str, Any]] = {
        k: dict(v) for k, v in (base.get("items") or {}).items() if isinstance(v, Mapping)
    }
    for sym, raw_row in (subset.get("items") or {}).items():
        if not isinstance(raw_row, Mapping):
            continue
        prev_row = merged_items.get(sym)
        if prev_row is None:
            merged_items[sym] = dict(raw_row)
            continue
        combined = dict(prev_row)
        for field, val in raw_row.items():
            if field == "custom_columns" and isinstance(val, Mapping):
                prev_cc = dict(prev_row.get("custom_columns") or {})
                for slug, cc_val in val.items():
                    if cc_val is not None or slug not in prev_cc:
                        prev_cc[slug] = cc_val
                combined["custom_columns"] = prev_cc
            elif val is not None or combined.get(field) is None:
                combined[field] = val
        merged_items[sym] = combined

    next_pending = _merge_export_pending_list(
        list(base.get("pending_symbols") or []),
        list(subset.get("pending_symbols") or []),
        polled_set,
    )
    next_snap = _merge_export_pending_list(
        list(base.get("snapshot_pending_symbols") or []),
        list(subset.get("snapshot_pending_symbols") or []),
        polled_set,
    )
    next_val = _merge_export_pending_list(
        list(base.get("pending_valuation_symbols") or []),
        list(subset.get("pending_valuation_symbols") or []),
        polled_set,
    )
    next_custom = _merge_export_pending_list(
        list(base.get("pending_custom_column_symbols") or []),
        list(subset.get("pending_custom_column_symbols") or []),
        polled_set,
    )
    next_benchmarks = (
        list(subset.get("pending_benchmark_symbols") or [])
        if "pending_benchmark_symbols" in subset
        else list(base.get("pending_benchmark_symbols") or [])
    )
    return {
        **base,
        "items": merged_items,
        "custom_columns": subset.get("custom_columns") or base.get("custom_columns") or [],
        "custom_columns_error": (
            subset.get("custom_columns_error")
            if not next_custom
            else (subset.get("custom_columns_error") or base.get("custom_columns_error"))
        ),
        "custom_columns_error_code": (
            subset.get("custom_columns_error_code")
            if not next_custom
            else (subset.get("custom_columns_error_code") or base.get("custom_columns_error_code"))
        ),
        "pending_symbols": next_pending,
        "snapshot_pending_symbols": next_snap,
        "pending_valuation_symbols": next_val,
        "pending_custom_column_symbols": next_custom,
        "pending_benchmark_symbols": next_benchmarks,
    }


def _collect_export_pending_symbols(
    res: Mapping[str, Any],
    *,
    export_symbols: list[str],
    include_valuation: bool,
    include_custom_columns: bool,
) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    sources: list[Any] = [
        res.get("pending_symbols") or [],
        res.get("snapshot_pending_symbols") or [],
    ]
    if include_valuation:
        sources.append(res.get("pending_valuation_symbols") or [])
    if include_custom_columns:
        sources.append(res.get("pending_custom_column_symbols") or [])
    for bucket in sources:
        for sym in bucket:
            up = str(sym).strip().upper()
            if up and up not in seen:
                seen.add(up)
                out.append(up)
    if include_custom_columns and (res.get("pending_benchmark_symbols") or []):
        for sym in export_symbols:
            if sym not in seen:
                seen.add(sym)
                out.append(sym)
    return out


async def _fetch_export_metrics_bounded(
    uid: str,
    *,
    export_symbols: list[str],
    include_valuation: bool,
    include_custom_columns: bool,
    custom_column_slugs: list[str] | None,
) -> dict[str, Any]:
    if not export_symbols:
        return {
            "ok": True,
            "items": {},
            "custom_columns": [],
            "pending_symbols": [],
            "snapshot_pending_symbols": [],
            "pending_valuation_symbols": [],
            "pending_custom_column_symbols": [],
            "pending_benchmark_symbols": [],
        }

    svc = WatchlistMetricsService()
    deadline = time.monotonic() + max(0.05, float(EXPORT_MAX_WAIT_SECONDS))

    def _call_metrics(batch: list[str]) -> Any:
        return svc.get_metrics_for_user(
            uid,
            symbols=batch,
            include_valuation=include_valuation,
            include_custom_columns=include_custom_columns,
            custom_column_slugs=custom_column_slugs,
        )

    metrics_res: dict[str, Any] = {
        "ok": True,
        "items": {},
        "custom_columns": [],
        "pending_symbols": list(export_symbols),
        "snapshot_pending_symbols": list(export_symbols),
        "pending_valuation_symbols": list(export_symbols) if include_valuation else [],
        "pending_custom_column_symbols": list(export_symbols) if include_custom_columns else [],
        "pending_benchmark_symbols": [],
    }

    pending_syms: list[str] = list(export_symbols)
    attempted_syms: set[str] = set()
    batch_limit: int | None = None
    first_iteration = True

    while pending_syms:
        remaining = deadline - time.monotonic()
        if not first_iteration and remaining <= 0.05:
            break

        poll_batch = (
            pending_syms[:batch_limit]
            if batch_limit is not None and len(pending_syms) > batch_limit
            else list(pending_syms)
        )

        # Sleep only before re-polling already-attempted symbols; do not sleep
        # on the first call or when advancing to unpolled halves after a split.
        if not first_iteration and any(sym in attempted_syms for sym in poll_batch):
            sleep_s = min(
                max(0.0, float(EXPORT_POLL_INTERVAL_SECONDS)),
                max(0.0, deadline - time.monotonic()),
            )
            if sleep_s > 0:
                await asyncio.sleep(sleep_s)
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                break

        first_iteration = False
        remaining = max(0.05, deadline - time.monotonic())
        # Cap each multi-symbol or partial batch to half the remaining budget so
        # a timed-out call leaves room to halve and merge completed subsets.
        call_timeout = (
            max(0.05, remaining * 0.5)
            if (len(poll_batch) > 1 or len(poll_batch) < len(pending_syms)) and remaining > 0.10
            else remaining
        )

        try:
            subset = await asyncio.wait_for(_call_metrics(poll_batch), timeout=call_timeout)
        except TimeoutError:
            if len(poll_batch) > 1:
                batch_limit = max(1, len(poll_batch) // 2)
                continue
            if len(pending_syms) > 1:
                timed_out_sym = poll_batch[0]
                attempted_syms.add(timed_out_sym)
                pending_syms = [s for s in pending_syms if s != timed_out_sym] + [timed_out_sym]
                continue
            break

        attempted_syms.update(poll_batch)
        metrics_res = _merge_export_metrics_subset(metrics_res, subset, poll_batch)

        pending_syms = _collect_export_pending_symbols(
            metrics_res,
            export_symbols=export_symbols,
            include_valuation=include_valuation,
            include_custom_columns=include_custom_columns,
        )

        subset_timed_out = (
            subset.get("custom_columns_error_code") == "eval_timeout"
            or (
                bool(subset.get("custom_columns_error"))
                and bool(subset.get("pending_custom_column_symbols"))
            )
        )
        if subset_timed_out and len(pending_syms) > 1:
            if batch_limit is None or batch_limit >= len(pending_syms):
                batch_limit = max(1, len(pending_syms) // 2)
            elif len(poll_batch) > 1:
                batch_limit = min(batch_limit, max(1, len(poll_batch) // 2))

    return metrics_res


@router.get("/export")
@handle_api_exceptions("export personal watchlist csv", logger)
async def export_watchlist_csv_endpoint(
    user_id: CurrentUserId,
    tier: str | None = Query(default=None, description="Optional tier filter: all|core|watch|radar"),
    columns: str | None = Query(default=None, description="Optional comma-separated columns to export"),
    include_custom_columns: bool = Query(
        default=True,
        description="Whether to include the user's personal custom columns",
    ),
    locale: str | None = Query(
        default=None,
        description="Optional UI locale (e.g. zh-CN or en-US) for pending placeholder text",
    ),
    accept_language: str | None = Header(default=None, alias="Accept-Language"),
) -> Response:
    uid = str(user_id).strip()
    reject_company_system_auth(uid)
    norm_tier: str | None = None
    if tier is not None and str(tier).strip():
        tf = str(tier).strip().lower()
        if tf not in VALID_TIER_FILTERS:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "invalid_tier",
                    "message": f"分档参数仅支持 all / core / watch / radar，当前为 `{tier}`。",
                },
            )
        norm_tier = None if tf == "all" else tf

    summary = await list_user_coverage_summary(uid)
    companies = [
        *(summary.get("core") or []),
        *(summary.get("watch") or []),
        *(summary.get("radar") or []),
    ]
    filtered_companies = [
        c
        for c in companies
        if norm_tier is None or str(c.get("tier") or "").strip().lower() == norm_tier
    ]
    export_symbols = list(
        dict.fromkeys(
            str(c.get("ticker") or "").strip().upper()
            for c in filtered_companies
            if not c.get("is_private") and str(c.get("ticker") or "").strip()
        )
    )

    col_list = (
        [c.strip() for c in columns.split(",") if c.strip()]
        if columns
        else None
    )
    if col_list is not None:
        canon_cols = [TABLE_COLUMN_ALIASES.get(c, c) for c in col_list]
        selected_custom_slugs = list(
            dict.fromkeys(
                c[len(CUSTOM_REF_PREFIX) :]
                for c in canon_cols
                if c.startswith(CUSTOM_REF_PREFIX) and c[len(CUSTOM_REF_PREFIX) :]
            )
        )
        effective_include_custom = bool(include_custom_columns and selected_custom_slugs)
        needs_valuation = effective_include_custom or bool(
            set(canon_cols) & _EXPORT_VALUATION_COLS
        )
        needs_any_metrics = effective_include_custom or needs_valuation or bool(
            set(canon_cols) - _EXPORT_STATIC_COLS
        )
    else:
        selected_custom_slugs = None
        effective_include_custom = include_custom_columns
        needs_valuation = True
        needs_any_metrics = True

    if needs_any_metrics:
        metrics_res = await _fetch_export_metrics_bounded(
            uid,
            export_symbols=export_symbols,
            include_valuation=needs_valuation,
            include_custom_columns=effective_include_custom,
            custom_column_slugs=selected_custom_slugs,
        )
    else:
        metrics_res = {
            "ok": True,
            "items": {},
            "custom_columns": [],
            "pending_symbols": [],
            "snapshot_pending_symbols": [],
            "pending_valuation_symbols": [],
            "pending_custom_column_symbols": [],
            "pending_benchmark_symbols": [],
        }

    lang_hint = str(locale or accept_language or "").strip().lower()
    pending_placeholder = "pending" if lang_hint.startswith("en") else "待更新"

    custom_columns_meta = list(metrics_res.get("custom_columns") or [])
    if effective_include_custom and not custom_columns_meta:
        try:
            all_owned_cc = await list_custom_columns(uid)
            if selected_custom_slugs is not None:
                wanted = set(selected_custom_slugs)
                custom_columns_meta = [c for c in all_owned_cc if c.get("slug") in wanted]
            else:
                custom_columns_meta = all_owned_cc
        except Exception:
            custom_columns_meta = []

    try:
        csv_text, pending_cell_count = render_watchlist_csv_with_stats(
            companies=companies,
            metrics_by_ticker=metrics_res.get("items") or {},
            custom_columns=custom_columns_meta,
            columns=col_list,
            tier_filter=tier,
            pending_symbols=metrics_res.get("pending_symbols") or (),
            pending_valuation_symbols=metrics_res.get("pending_valuation_symbols") or (),
            pending_custom_column_symbols=metrics_res.get("pending_custom_column_symbols") or (),
            snapshot_pending_symbols=metrics_res.get("snapshot_pending_symbols") or (),
            pending_benchmark_symbols=metrics_res.get("pending_benchmark_symbols") or (),
            pending_placeholder=pending_placeholder,
        )
    except WatchlistViewValidationError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    return Response(
        content=csv_text.encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="watchlist.csv"',
            "X-Watchlist-Export-Pending-Count": str(pending_cell_count),
            "Access-Control-Expose-Headers": "Content-Disposition, X-Watchlist-Export-Pending-Count",
        },
    )


@router.get("/tier-policies")
@handle_api_exceptions("get personal watchlist tier policies", logger)
async def get_watchlist_tier_policies_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    uid = str(user_id).strip()
    reject_company_system_auth(uid)
    policies = await get_user_tier_policies(uid)
    return {
        "ok": True,
        "user_id": uid,
        "policies": {t: p.to_dict() for t, p in policies.items()},
        "defaults": {t: p.to_dict() for t, p in DEFAULT_TIER_POLICIES.items()},
        "presets": get_tier_policy_presets(),
    }


@router.post("/tier-policies/preview")
@handle_api_exceptions("preview personal watchlist tier policy change", logger)
async def preview_watchlist_tier_policy_endpoint(
    body: TierPolicyPreviewRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    uid = str(user_id).strip()
    reject_company_system_auth(uid)
    act = str(body.action or "set_tier_policy").strip().lower()
    if act not in ("set_tier_policy", "reset_tier_policy"):
        raise HTTPException(
            status_code=400,
            detail="action 仅支持 set_tier_policy 或 reset_tier_policy。",
        )
    patch = _extract_tier_policy_patch(body) if act == "set_tier_policy" else None
    try:
        return await WatchlistMutationService().preview_mutation(
            uid,
            action=act,
            tier=body.tier,
            policy=patch,
            override_user_pause=body.override_user_pause,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/tier-policies/{tier}")
@handle_api_exceptions("update personal watchlist tier policy", logger)
async def update_watchlist_tier_policy_endpoint(
    tier: str,
    body: TierPolicyCommitRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    uid = str(user_id).strip()
    reject_company_system_auth(uid)
    try:
        return await WatchlistMutationService().execute_mutation(
            uid,
            action="set_tier_policy",
            snapshot_id=body.snapshot_id,
            tier=tier,
            expected_policy_version=body.expected_policy_version,
            expected_roster_hash=body.expected_roster_hash,
            override_user_pause=body.override_user_pause,
            source="ui",
        )
    except WatchlistScopeChangedError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/tier-policies/{tier}/reset")
@handle_api_exceptions("reset personal watchlist tier policy", logger)
async def reset_watchlist_tier_policy_endpoint(
    tier: str,
    body: TierPolicyCommitRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    uid = str(user_id).strip()
    reject_company_system_auth(uid)
    try:
        return await WatchlistMutationService().execute_mutation(
            uid,
            action="reset_tier_policy",
            snapshot_id=body.snapshot_id,
            tier=tier,
            expected_policy_version=body.expected_policy_version,
            expected_roster_hash=body.expected_roster_hash,
            override_user_pause=body.override_user_pause,
            source="ui",
        )
    except WatchlistScopeChangedError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/preview")
@handle_api_exceptions("preview personal watchlist mutation", logger)
async def preview_watchlist_mutation_endpoint(
    body: WatchlistPreviewRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    uid = str(user_id).strip()
    reject_company_system_auth(uid)
    try:
        preview = await WatchlistMutationService().preview_mutation(
            uid,
            action=body.action,
            tickers=body.tickers,
            tier=body.tier,
            policy=body.policy,
            label=body.label,
            criteria=body.criteria,
            default_tier=body.default_tier,
            auto_refresh=body.auto_refresh,
            group_id=body.group_id,
            tags=body.tags,
            override_user_pause=body.override_user_pause,
        )
    except CoverageDataSourceError as exc:
        raise HTTPException(status_code=503, detail=exc.to_dict()) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return preview


@router.post("/mutate")
@handle_api_exceptions("mutate personal watchlist", logger)
async def mutate_watchlist_endpoint(
    body: WatchlistMutateRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    uid = str(user_id).strip()
    reject_company_system_auth(uid)
    if str(body.action or "").strip().lower() == "resolve_group":
        raise HTTPException(
            status_code=400,
            detail="resolve_group is an internal-only action and cannot be invoked via /watchlist/mutate",
        )

    try:
        return await WatchlistMutationService().execute_mutation(
            uid,
            action=body.action,
            snapshot_id=body.snapshot_id,
            tickers=body.tickers,
            tier=body.tier,
            policy=body.policy,
            expected_policy_version=body.expected_policy_version,
            expected_roster_hash=body.expected_roster_hash,
            source="ui",
            label=body.label,
            criteria=body.criteria,
            default_tier=body.default_tier,
            auto_refresh=body.auto_refresh,
            group_id=body.group_id,
            tags=body.tags,
            override_user_pause=body.override_user_pause,
        )
    except WatchlistScopeChangedError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    except CoverageDataSourceError as exc:
        raise HTTPException(status_code=503, detail=exc.to_dict()) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/reconcile")
@handle_api_exceptions("reconcile personal watchlist outbox jobs", logger)
async def reconcile_watchlist_endpoint(
    user_id: CurrentUserId,
    body: WatchlistReconcileRequest | None = None,
) -> dict[str, Any]:
    uid = str(user_id).strip()
    reject_company_system_auth(uid)
    req = body or WatchlistReconcileRequest()
    reconciler = TierPolicyReconciler()
    if req.job_id:
        res = await reconciler.reconcile_job(uid, req.job_id, sync_home=req.sync_home)
        if res.get("error") == "job_not_found":
            raise HTTPException(status_code=404, detail="Reconcile job not found")
        return res
    return await reconciler.reconcile_pending_jobs(uid, sync_home=req.sync_home)
