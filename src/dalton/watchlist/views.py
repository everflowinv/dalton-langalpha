"""Personal Watchlist multi-view presets (`dalton_watchlist_views`) and CSV export (§9 #6, Batch 3)."""

from __future__ import annotations

import csv
import io
import json
import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from psycopg.rows import dict_row

from src.dalton.company_identity import is_company_system_user
from src.dalton.watchlist.custom_columns import (
    CUSTOM_REF_PREFIX,
    CustomColumnValidationError,
    list_custom_columns,
    validate_slug,
)
from src.dalton.watchlist.table_state import (
    TABLE_BUILTIN_COLUMNS,
    TABLE_COLUMN_ALIASES,
    TABLE_SORTABLE_BUILTIN_COLUMNS,
    VALID_SORT_DIRECTIONS,
    VALID_TIER_FILTERS,
)
from src.server.database.pool import get_db_connection

MAX_WATCHLIST_VIEWS_PER_USER = 20
MAX_VIEW_NAME_LENGTH = 80
MAX_VIEW_COLUMNS = 45

VIEW_BUILTIN_COLUMNS: frozenset[str] = TABLE_BUILTIN_COLUMNS - {"symbol_name"}

DEFAULT_EXPORT_COLUMNS: tuple[str, ...] = (
    "tier",
    "price",
    "chg_1d",
    "chg_1w",
    "chg_1m",
    "chg_3m",
    "pe_fy1",
    "pe_fy2",
    "range_52w",
    "rsi_14d",
    "rsi_30d",
    "market_cap",
    "next_earnings",
)

_EXPORT_COL_HEADERS: dict[str, str] = {
    "tier": "Tier",
    "price": "Price",
    "chg_1d": "1D%",
    "chg_1w": "1W%",
    "chg_1m": "1M%",
    "chg_3m": "3M%",
    "chg_ytd": "YTD%",
    "chg_1y": "1Y%",
    "pe_fy1": "FY1 P/E",
    "pe_fy2": "FY2 P/E",
    "eps_growth_fy2": "FY2 EPS Gr%",
    "range_52w": "52W Pos%",
    "rsi_14d": "14D RSI",
    "rsi_30d": "30D RSI",
    "vol_ratio_5_20": "Vol Ratio 5/20",
    "market_cap": "Market Cap",
    "next_earnings": "Next Earnings",
    "peer_group": "Peer Group",
    "tags": "Tags",
}

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


class WatchlistViewValidationError(ValueError):
    """Raised when a watchlist view preset payload fails validation."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


class WatchlistViewNotFoundError(LookupError):
    """Raised when a requested watchlist view preset does not exist for the user."""

    def __init__(self, message: str = "未找到对应的表头预设。") -> None:
        self.code = "not_found"
        self.message = message
        super().__init__(message)


def _require_human_user(user_id: str) -> str:
    uid = str(user_id or "").strip()
    if not uid or is_company_system_user(uid):
        raise WatchlistViewValidationError(
            "invalid_user",
            "个人视图预设仅限人类用户本人读写。",
        )
    return uid


async def _acquire_views_lock(conn: Any, user_id: str) -> None:
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))",
            (f"dalton_watchlist_views:{user_id}",),
        )


def validate_view_name(name: Any) -> str:
    if not isinstance(name, str) or not name.strip():
        raise WatchlistViewValidationError("invalid_name", "预设名称不能为空。")
    clean = name.strip()
    if len(clean) > MAX_VIEW_NAME_LENGTH:
        raise WatchlistViewValidationError(
            "invalid_name",
            f"预设名称不能超过 {MAX_VIEW_NAME_LENGTH} 个字符。",
        )
    return clean


def _canonicalize_column_key(
    raw_key: Any,
    *,
    owned_custom_slugs: set[str],
    allow_unknown_custom: bool = False,
) -> str:
    if not isinstance(raw_key, str) or not raw_key.strip():
        raise WatchlistViewValidationError("invalid_columns", "列标识必须为非空字符串。")
    key = raw_key.strip()
    key = TABLE_COLUMN_ALIASES.get(key, key)
    if key in VIEW_BUILTIN_COLUMNS:
        return key
    if key.startswith(CUSTOM_REF_PREFIX):
        raw_slug = key[len(CUSTOM_REF_PREFIX) :]
        try:
            slug = validate_slug(raw_slug)
        except CustomColumnValidationError as exc:
            raise WatchlistViewValidationError("invalid_columns", exc.message) from exc
        if not allow_unknown_custom and slug not in owned_custom_slugs:
            raise WatchlistViewValidationError(
                "unknown_custom_column",
                f"自定义列 `custom:{slug}` 不存在或不属于当前用户。",
            )
        return f"{CUSTOM_REF_PREFIX}{slug}"
    raise WatchlistViewValidationError("invalid_columns", f"不支持的列标识 `{key}`。")


def validate_view_columns(
    columns: Any,
    *,
    owned_custom_slugs: set[str],
) -> list[str]:
    if isinstance(columns, str) or not isinstance(columns, Sequence) or len(columns) == 0:
        raise WatchlistViewValidationError("invalid_columns", "请至少选择一列。")
    if len(columns) > MAX_VIEW_COLUMNS:
        raise WatchlistViewValidationError(
            "invalid_columns",
            f"视图预设最多包含 {MAX_VIEW_COLUMNS} 列。",
        )
    deduped = list(
        dict.fromkeys(
            _canonicalize_column_key(k, owned_custom_slugs=owned_custom_slugs)
            for k in columns
        )
    )
    if not deduped:
        raise WatchlistViewValidationError("invalid_columns", "请至少选择一列。")
    return deduped


def validate_view_state(
    view_state: Any,
    *,
    owned_custom_slugs: set[str],
) -> dict[str, Any]:
    if view_state is None:
        return {}
    if not isinstance(view_state, Mapping):
        raise WatchlistViewValidationError("invalid_view_state", "view_state 必须为对象。")

    out: dict[str, Any] = {}
    if "tier_filter" in view_state and view_state["tier_filter"] is not None:
        tf = str(view_state["tier_filter"]).strip().lower()
        if tf not in VALID_TIER_FILTERS:
            raise WatchlistViewValidationError(
                "invalid_view_state",
                f"分档筛选仅支持 all / core / watch / radar，当前为 `{view_state['tier_filter']}`。",
            )
        out["tier_filter"] = tf

    if "sort_field" in view_state:
        raw_sort = view_state["sort_field"]
        if raw_sort is None or str(raw_sort).strip() == "":
            out["sort_field"] = None
        else:
            sf = str(raw_sort).strip()
            sf = TABLE_COLUMN_ALIASES.get(sf, sf)
            if sf in ("ticker", "symbol_name"):
                out["sort_field"] = "ticker"
            elif sf in TABLE_SORTABLE_BUILTIN_COLUMNS:
                out["sort_field"] = sf
            elif sf.startswith(CUSTOM_REF_PREFIX):
                canon = _canonicalize_column_key(sf, owned_custom_slugs=owned_custom_slugs)
                out["sort_field"] = canon
            else:
                raise WatchlistViewValidationError(
                    "invalid_view_state",
                    f"不支持的排序列 `{sf}`。",
                )

    if "sort_dir" in view_state and view_state["sort_dir"] is not None:
        sd = str(view_state["sort_dir"]).strip().lower()
        if sd not in VALID_SORT_DIRECTIONS:
            raise WatchlistViewValidationError(
                "invalid_view_state",
                f"排序方向仅支持 asc 或 desc，当前为 `{view_state['sort_dir']}`。",
            )
        out["sort_dir"] = sd

    if "grouped_by_tier" in view_state and view_state["grouped_by_tier"] is not None:
        out["grouped_by_tier"] = bool(view_state["grouped_by_tier"])

    if "holdings_only" in view_state and view_state["holdings_only"] is not None:
        out["holdings_only"] = bool(view_state["holdings_only"])

    return out


def _normalize_view_row(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    raw_cols = row.get("columns")
    if isinstance(raw_cols, str):
        try:
            raw_cols = json.loads(raw_cols)
        except Exception:
            raw_cols = []
    cols = [str(c) for c in raw_cols] if isinstance(raw_cols, list) else []

    raw_state = row.get("view_state")
    if isinstance(raw_state, str):
        try:
            raw_state = json.loads(raw_state)
        except Exception:
            raw_state = {}
    state = dict(raw_state) if isinstance(raw_state, Mapping) else {}

    created_at = row.get("created_at")
    updated_at = row.get("updated_at")
    return {
        "view_id": str(row.get("view_id") or ""),
        "user_id": str(row.get("user_id") or ""),
        "name": str(row.get("name") or ""),
        "is_default": bool(row.get("is_default", False)),
        "columns": cols,
        "view_state": state,
        "created_at": created_at.isoformat() if isinstance(created_at, datetime) else created_at,
        "updated_at": updated_at.isoformat() if isinstance(updated_at, datetime) else updated_at,
    }


def _sanitize_view_against_custom_slugs(
    view: dict[str, Any],
    *,
    owned_custom_slugs: set[str],
) -> tuple[dict[str, Any], bool]:
    """Filter out deleted/unknown custom column references from a preset's columns and sort_field."""
    changed = False
    raw_cols = view.get("columns")
    cleaned_cols: list[str] = []
    seen: set[str] = set()
    if isinstance(raw_cols, list):
        for raw_c in raw_cols:
            c = TABLE_COLUMN_ALIASES.get(str(raw_c or "").strip(), str(raw_c or "").strip())
            if not c or c in seen:
                changed = True
                continue
            if c in VIEW_BUILTIN_COLUMNS:
                seen.add(c)
                cleaned_cols.append(c)
            elif c.startswith(CUSTOM_REF_PREFIX):
                slug = c[len(CUSTOM_REF_PREFIX) :]
                if slug in owned_custom_slugs:
                    seen.add(c)
                    cleaned_cols.append(c)
                else:
                    changed = True
            else:
                changed = True
    if not cleaned_cols:
        cleaned_cols = list(DEFAULT_EXPORT_COLUMNS)
        changed = True
    elif cleaned_cols != raw_cols:
        changed = True

    raw_state = view.get("view_state")
    cleaned_state = dict(raw_state) if isinstance(raw_state, Mapping) else {}
    sf = cleaned_state.get("sort_field")
    if isinstance(sf, str) and sf.strip().startswith(CUSTOM_REF_PREFIX):
        slug = sf.strip()[len(CUSTOM_REF_PREFIX) :]
        if slug not in owned_custom_slugs:
            cleaned_state["sort_field"] = None
            changed = True

    if not changed:
        return view, False
    return {**view, "columns": cleaned_cols, "view_state": cleaned_state}, True


async def cleanup_custom_column_from_views(
    user_id: str,
    slug: str,
    *,
    conn: Any,
) -> int:
    """Remove references to a deleted custom column from all of `user_id`'s view presets."""
    uid = _require_human_user(user_id)
    target_key = f"{CUSTOM_REF_PREFIX}{str(slug).strip()}"
    if not slug or not str(slug).strip():
        return 0

    await _acquire_views_lock(conn, uid)
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT view_id::text AS view_id, user_id, name, is_default,
                   columns, view_state, created_at, updated_at
            FROM dalton_watchlist_views
            WHERE user_id = %s
            ORDER BY is_default DESC, created_at ASC, view_id ASC
            """,
            (uid,),
        )
        rows = await cur.fetchall()

    updated_count = 0
    now_utc = datetime.now(timezone.utc)
    for row in rows or []:
        norm = _normalize_view_row(row)
        if norm is None:
            continue
        cols = list(norm.get("columns") or [])
        state = dict(norm.get("view_state") or {})
        new_cols = [c for c in cols if c != target_key]
        cols_changed = len(new_cols) != len(cols)
        if cols_changed and not new_cols:
            new_cols = list(DEFAULT_EXPORT_COLUMNS)

        state_changed = False
        if state.get("sort_field") in (target_key, str(slug).strip()):
            state["sort_field"] = None
            state_changed = True

        if cols_changed or state_changed:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_watchlist_views
                    SET columns = %s::jsonb,
                        view_state = %s::jsonb,
                        updated_at = %s
                    WHERE user_id = %s AND view_id = %s::uuid
                    """,
                    (
                        json.dumps(new_cols, ensure_ascii=False),
                        json.dumps(state, ensure_ascii=False),
                        now_utc,
                        uid,
                        norm["view_id"],
                    ),
                )
            updated_count += 1
    return updated_count


async def list_watchlist_views(
    user_id: str,
    *,
    conn: Any = None,
    sanitize: bool = True,
) -> list[dict[str, Any]]:
    """List personal watchlist column view presets owned by ``user_id``."""
    uid = _require_human_user(user_id)

    async def _run(c: Any) -> list[dict[str, Any]]:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT view_id::text AS view_id, user_id, name, is_default,
                       columns, view_state, created_at, updated_at
                FROM dalton_watchlist_views
                WHERE user_id = %s
                ORDER BY is_default DESC, created_at ASC, view_id ASC
                """,
                (uid,),
            )
            rows = await cur.fetchall()
        owned_slugs: set[str] | None = None
        if sanitize and rows:
            owned_cols = await list_custom_columns(uid, conn=c)
            owned_slugs = {str(col["slug"]) for col in owned_cols if col.get("slug")}
        out: list[dict[str, Any]] = []
        for r in rows or []:
            norm = _normalize_view_row(r)
            if norm is not None:
                if owned_slugs is not None:
                    norm, _ = _sanitize_view_against_custom_slugs(
                        norm, owned_custom_slugs=owned_slugs
                    )
                out.append(norm)
        return out

    if conn is not None:
        return await _run(conn)
    async with get_db_connection() as c:
        return await _run(c)


async def create_watchlist_view(
    user_id: str,
    *,
    name: str,
    columns: Sequence[str],
    view_state: Mapping[str, Any] | None = None,
    is_default: bool = False,
    conn: Any = None,
) -> dict[str, Any]:
    """Create a personal watchlist view preset owned by ``user_id``."""
    uid = _require_human_user(user_id)
    clean_name = validate_view_name(name)

    async def _run(c: Any) -> dict[str, Any]:
        await _acquire_views_lock(c, uid)
        existing = await list_watchlist_views(uid, conn=c, sanitize=False)
        if len(existing) >= MAX_WATCHLIST_VIEWS_PER_USER:
            raise WatchlistViewValidationError(
                "max_views_exceeded",
                f"个人表头预设最多保存 {MAX_WATCHLIST_VIEWS_PER_USER} 套，请先删除不再使用的预设。",
            )
        if any(row.get("name") == clean_name for row in existing):
            raise WatchlistViewValidationError(
                "duplicate_name",
                f"已存在名为「{clean_name}」的表头预设，请更换名称或更新已有预设。",
            )

        owned_cols = await list_custom_columns(uid, conn=c)
        owned_slugs = {str(col["slug"]) for col in owned_cols if col.get("slug")}
        clean_columns = validate_view_columns(columns, owned_custom_slugs=owned_slugs)
        clean_state = validate_view_state(view_state, owned_custom_slugs=owned_slugs)

        if is_default:
            async with c.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_watchlist_views
                    SET is_default = FALSE
                    WHERE user_id = %s AND is_default = TRUE
                    """,
                    (uid,),
                )

        vid = str(uuid.uuid4())
        now_utc = datetime.now(timezone.utc)
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                INSERT INTO dalton_watchlist_views (
                    view_id, user_id, name, is_default, columns, view_state, created_at, updated_at
                )
                VALUES (%s::uuid, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s)
                RETURNING view_id::text AS view_id, user_id, name, is_default,
                          columns, view_state, created_at, updated_at
                """,
                (
                    vid,
                    uid,
                    clean_name,
                    bool(is_default),
                    json.dumps(clean_columns, ensure_ascii=False),
                    json.dumps(clean_state, ensure_ascii=False),
                    now_utc,
                    now_utc,
                ),
            )
            inserted = await cur.fetchone()
            return _normalize_view_row(inserted) or {
                "view_id": vid,
                "user_id": uid,
                "name": clean_name,
                "is_default": bool(is_default),
                "columns": clean_columns,
                "view_state": clean_state,
                "created_at": now_utc.isoformat(),
                "updated_at": now_utc.isoformat(),
            }

    if conn is not None:
        return await _run(conn)
    async with get_db_connection() as c, c.transaction():
        return await _run(c)


async def update_watchlist_view(
    user_id: str,
    view_id: str,
    *,
    name: str | None = None,
    columns: Sequence[str] | None = None,
    view_state: Mapping[str, Any] | None = None,
    is_default: bool | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Update a personal watchlist view preset owned by ``user_id``."""
    uid = _require_human_user(user_id)
    try:
        vid = str(uuid.UUID(str(view_id).strip()))
    except ValueError as exc:
        raise WatchlistViewNotFoundError("表头预设 ID 格式无效。") from exc

    validated_name = validate_view_name(name) if name is not None else None

    async def _run(c: Any) -> dict[str, Any]:
        await _acquire_views_lock(c, uid)
        existing = await list_watchlist_views(uid, conn=c, sanitize=False)
        target = next((row for row in existing if row.get("view_id") == vid), None)
        if target is None:
            raise WatchlistViewNotFoundError()

        new_name = validated_name if validated_name is not None else str(target["name"])
        if any(row.get("view_id") != vid and row.get("name") == new_name for row in existing):
            raise WatchlistViewValidationError(
                "duplicate_name",
                f"已存在名为「{new_name}」的表头预设，请更换名称。",
            )

        owned_cols = await list_custom_columns(uid, conn=c)
        owned_slugs = {str(col["slug"]) for col in owned_cols if col.get("slug")}
        sanitized_target, _ = _sanitize_view_against_custom_slugs(
            target, owned_custom_slugs=owned_slugs
        )

        new_columns = (
            validate_view_columns(columns, owned_custom_slugs=owned_slugs)
            if columns is not None
            else list(sanitized_target.get("columns") or [])
        )
        new_state = (
            validate_view_state(view_state, owned_custom_slugs=owned_slugs)
            if view_state is not None
            else dict(sanitized_target.get("view_state") or {})
        )
        new_default = bool(is_default) if is_default is not None else bool(target.get("is_default"))

        if is_default is True:
            async with c.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_watchlist_views
                    SET is_default = FALSE
                    WHERE user_id = %s AND view_id != %s::uuid AND is_default = TRUE
                    """,
                    (uid, vid),
                )

        now_utc = datetime.now(timezone.utc)
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                UPDATE dalton_watchlist_views
                SET name = %s,
                    is_default = %s,
                    columns = %s::jsonb,
                    view_state = %s::jsonb,
                    updated_at = %s
                WHERE user_id = %s AND view_id = %s::uuid
                RETURNING view_id::text AS view_id, user_id, name, is_default,
                          columns, view_state, created_at, updated_at
                """,
                (
                    new_name,
                    new_default,
                    json.dumps(new_columns, ensure_ascii=False),
                    json.dumps(new_state, ensure_ascii=False),
                    now_utc,
                    uid,
                    vid,
                ),
            )
            updated = await cur.fetchone()
            if updated is None:
                raise WatchlistViewNotFoundError()
            return _normalize_view_row(updated)  # type: ignore[return-value]

    if conn is not None:
        return await _run(conn)
    async with get_db_connection() as c, c.transaction():
        return await _run(c)


async def delete_watchlist_view(
    user_id: str,
    view_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any]:
    """Delete a personal watchlist view preset owned by ``user_id``."""
    uid = _require_human_user(user_id)
    try:
        vid = str(uuid.UUID(str(view_id).strip()))
    except ValueError as exc:
        raise WatchlistViewNotFoundError("表头预设 ID 格式无效。") from exc

    async def _run(c: Any) -> dict[str, Any]:
        await _acquire_views_lock(c, uid)
        async with c.cursor() as cur:
            await cur.execute(
                """
                DELETE FROM dalton_watchlist_views
                WHERE user_id = %s AND view_id = %s::uuid
                RETURNING view_id::text
                """,
                (uid, vid),
            )
            deleted = await cur.fetchone()
            if deleted is None:
                raise WatchlistViewNotFoundError()
        return {"ok": True, "deleted": True, "view_id": vid}

    if conn is not None:
        return await _run(conn)
    async with get_db_connection() as c, c.transaction():
        return await _run(c)


def _safe_csv_text(val: Any) -> str:
    text = str(val or "")
    if text and text[0] in _FORMULA_PREFIXES:
        return "'" + text
    return text


def _format_custom_csv_value(val: Any, col_meta: Mapping[str, Any] | None) -> str:
    if val is None or not isinstance(val, (int, float)):
        return ""
    fmt = str((col_meta or {}).get("format_type") or "number")
    decimals = int((col_meta or {}).get("decimals", 2))
    decimals = max(0, min(4, decimals))
    if fmt == "percent":
        return f"{val:.{decimals}f}%"
    if fmt == "multiple":
        return f"{val:.{decimals}f}x"
    return f"{val:.{decimals}f}"


_VALUATION_EXPORT_COLS: frozenset[str] = frozenset({"pe_fy1", "pe_fy2", "eps_growth_fy2"})
_SNAPSHOT_EXPORT_COLS: frozenset[str] = frozenset({"price", "chg_1d"})
_BARS_EXPORT_COLS: frozenset[str] = frozenset(
    {
        "chg_1w",
        "chg_1m",
        "chg_3m",
        "chg_ytd",
        "chg_1y",
        "range_52w",
        "rsi_14d",
        "rsi_30d",
        "vol_ratio_5_20",
        "market_cap",
    }
)


def _format_builtin_csv_cell(
    col: str,
    company: Mapping[str, Any],
    metric: Mapping[str, Any] | None,
    *,
    is_pending: bool = False,
    pending_placeholder: str = "待更新",
) -> tuple[str, bool]:
    is_private = bool(company.get("is_private") or (metric or {}).get("is_private"))
    if col == "tier":
        return str(company.get("tier") or ""), False
    if col == "peer_group":
        return _safe_csv_text(company.get("peer_group") or ""), False
    if col == "tags":
        raw_tags = company.get("tags") or []
        return _safe_csv_text("; ".join(str(t) for t in raw_tags if str(t).strip())), False
    if is_private:
        return ("Unlisted" if col in ("price", "pe_fy1", "pe_fy2", "eps_growth_fy2") else ""), False
    if col == "next_earnings":
        return str((metric or {}).get("next_earnings") or ""), False
    if not metric:
        return (pending_placeholder, True) if is_pending else ("", False)
    if col == "price":
        v = metric.get("price")
        if v is None:
            return (pending_placeholder, True) if is_pending else ("", False)
        return f"{float(v):.2f}", False
    if col in ("chg_1d", "chg_1w", "chg_1m", "chg_3m", "chg_ytd", "chg_1y"):
        v = metric.get(col)
        if v is None:
            return (pending_placeholder, True) if is_pending else ("", False)
        return f"{float(v):.2f}%", False
    if col in ("pe_fy1", "pe_fy2", "eps_growth_fy2"):
        val_meta = metric.get("valuation") if isinstance(metric.get("valuation"), Mapping) else {}
        status = val_meta.get(f"{col}_status") or val_meta.get("status")
        if status == "loss":
            return "NM", False
        if status == "unlisted":
            return "Unlisted", False
        v = metric.get(col)
        if v is None:
            return (pending_placeholder, True) if is_pending else ("", False)
        return (f"{float(v):.2f}%" if col == "eps_growth_fy2" else f"{float(v):.1f}x"), False
    if col == "range_52w":
        v = metric.get("position_52w")
        if v is None:
            return (pending_placeholder, True) if is_pending else ("", False)
        return f"{float(v):.1f}%", False
    if col in ("rsi_14d", "rsi_30d"):
        v = metric.get(col)
        if v is None:
            return (pending_placeholder, True) if is_pending else ("", False)
        return f"{float(v):.1f}", False
    if col == "vol_ratio_5_20":
        v = metric.get("vol_ratio_5_20")
        if v is None:
            return (pending_placeholder, True) if is_pending else ("", False)
        return f"{float(v):.2f}", False
    if col == "market_cap":
        v = metric.get("market_cap")
        if v is None:
            return (pending_placeholder, True) if is_pending else ("", False)
        return f"{float(v):.0f}", False
    return "", False


def render_watchlist_csv_with_stats(
    *,
    companies: Sequence[Mapping[str, Any]],
    metrics_by_ticker: Mapping[str, Mapping[str, Any]],
    custom_columns: Sequence[Mapping[str, Any]] = (),
    columns: Sequence[str] | None = None,
    tier_filter: str | None = None,
    pending_symbols: Collection[str] = (),
    pending_valuation_symbols: Collection[str] = (),
    pending_custom_column_symbols: Collection[str] = (),
    snapshot_pending_symbols: Collection[str] = (),
    pending_benchmark_symbols: Collection[str] = (),
    pending_placeholder: str = "待更新",
) -> tuple[str, int]:
    """Render the user's personal watchlist and metrics into a UTF-8 CSV string and pending cell count."""
    norm_tier: str | None = None
    if tier_filter is not None and str(tier_filter).strip():
        tf = str(tier_filter).strip().lower()
        if tf not in VALID_TIER_FILTERS:
            raise WatchlistViewValidationError(
                "invalid_tier",
                f"分档参数仅支持 all / core / watch / radar，当前为 `{tier_filter}`。",
            )
        norm_tier = None if tf == "all" else tf

    pending_set = {str(s).strip().upper() for s in pending_symbols if str(s).strip()}
    pending_val_set = {str(s).strip().upper() for s in pending_valuation_symbols if str(s).strip()}
    pending_custom_set = {
        str(s).strip().upper() for s in pending_custom_column_symbols if str(s).strip()
    }
    snapshot_pending_set = {
        str(s).strip().upper() for s in snapshot_pending_symbols if str(s).strip()
    }
    has_pending_benchmarks = any(str(s).strip() for s in pending_benchmark_symbols)

    custom_by_slug = {
        str(c["slug"]): c for c in custom_columns if isinstance(c, Mapping) and c.get("slug")
    }
    owned_slugs = set(custom_by_slug)

    if columns is not None and len(columns) > 0:
        selected_cols: list[str] = []
        seen: set[str] = set()
        for raw_col in columns:
            c = str(raw_col or "").strip()
            c = TABLE_COLUMN_ALIASES.get(c, c)
            if not c or c == "symbol_name" or c in seen:
                continue
            if c in VIEW_BUILTIN_COLUMNS:
                seen.add(c)
                selected_cols.append(c)
            elif c.startswith(CUSTOM_REF_PREFIX):
                slug = c[len(CUSTOM_REF_PREFIX) :]
                if slug in owned_slugs:
                    seen.add(c)
                    selected_cols.append(c)
    else:
        selected_cols = list(DEFAULT_EXPORT_COLUMNS) + [
            f"{CUSTOM_REF_PREFIX}{slug}" for slug in custom_by_slug
        ]

    headers = ["Ticker", "Name"]
    for col in selected_cols:
        if col.startswith(CUSTOM_REF_PREFIX):
            slug = col[len(CUSTOM_REF_PREFIX) :]
            meta = custom_by_slug.get(slug)
            headers.append(_safe_csv_text((meta or {}).get("label") or col))
        else:
            headers.append(_EXPORT_COL_HEADERS.get(col, col))

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(headers)

    pending_cell_count = 0
    for comp in companies:
        if norm_tier is not None and str(comp.get("tier") or "").strip().lower() != norm_tier:
            continue
        ticker = str(comp.get("ticker") or "").strip().upper()
        name = str(comp.get("name") or ticker)
        metric = metrics_by_ticker.get(ticker)
        row_cells = [_safe_csv_text(ticker), _safe_csv_text(name)]
        is_priv = bool(comp.get("is_private") or (metric or {}).get("is_private"))
        for col in selected_cols:
            if col.startswith(CUSTOM_REF_PREFIX):
                slug = col[len(CUSTOM_REF_PREFIX) :]
                if is_priv:
                    row_cells.append("")
                else:
                    custom_vals = metric.get("custom_columns") if isinstance(metric, Mapping) else None
                    raw_val = (
                        custom_vals.get(slug) if isinstance(custom_vals, Mapping) else None
                    )
                    formatted = _format_custom_csv_value(raw_val, custom_by_slug.get(slug))
                    custom_is_pending = (
                        ticker in pending_custom_set
                        or ticker in pending_set
                        or has_pending_benchmarks
                    )
                    if not formatted and custom_is_pending:
                        row_cells.append(pending_placeholder)
                        pending_cell_count += 1
                    else:
                        row_cells.append(formatted)
            else:
                if col in _VALUATION_EXPORT_COLS:
                    col_pending = ticker in pending_val_set or ticker in pending_set
                elif col in _SNAPSHOT_EXPORT_COLS:
                    col_pending = ticker in snapshot_pending_set or ticker in pending_set
                elif col in _BARS_EXPORT_COLS:
                    col_pending = ticker in pending_set
                else:
                    col_pending = False
                cell_text, was_pending = _format_builtin_csv_cell(
                    col,
                    comp,
                    metric,
                    is_pending=col_pending,
                    pending_placeholder=pending_placeholder,
                )
                row_cells.append(cell_text)
                if was_pending:
                    pending_cell_count += 1
        writer.writerow(row_cells)

    return buf.getvalue(), pending_cell_count


def render_watchlist_csv(
    *,
    companies: Sequence[Mapping[str, Any]],
    metrics_by_ticker: Mapping[str, Mapping[str, Any]],
    custom_columns: Sequence[Mapping[str, Any]] = (),
    columns: Sequence[str] | None = None,
    tier_filter: str | None = None,
    pending_symbols: Collection[str] = (),
    pending_valuation_symbols: Collection[str] = (),
    pending_custom_column_symbols: Collection[str] = (),
    snapshot_pending_symbols: Collection[str] = (),
    pending_benchmark_symbols: Collection[str] = (),
    pending_placeholder: str = "待更新",
) -> str:
    """Render the user's personal watchlist and metrics into a UTF-8 CSV string."""
    csv_text, _ = render_watchlist_csv_with_stats(
        companies=companies,
        metrics_by_ticker=metrics_by_ticker,
        custom_columns=custom_columns,
        columns=columns,
        tier_filter=tier_filter,
        pending_symbols=pending_symbols,
        pending_valuation_symbols=pending_valuation_symbols,
        pending_custom_column_symbols=pending_custom_column_symbols,
        snapshot_pending_symbols=snapshot_pending_symbols,
        pending_benchmark_symbols=pending_benchmark_symbols,
        pending_placeholder=pending_placeholder,
    )
    return csv_text


__all__ = [
    "DEFAULT_EXPORT_COLUMNS",
    "MAX_VIEW_COLUMNS",
    "MAX_VIEW_NAME_LENGTH",
    "MAX_WATCHLIST_VIEWS_PER_USER",
    "VIEW_BUILTIN_COLUMNS",
    "WatchlistViewNotFoundError",
    "WatchlistViewValidationError",
    "cleanup_custom_column_from_views",
    "create_watchlist_view",
    "delete_watchlist_view",
    "list_watchlist_views",
    "render_watchlist_csv",
    "render_watchlist_csv_with_stats",
    "update_watchlist_view",
    "validate_view_columns",
    "validate_view_name",
    "validate_view_state",
]
