"""Validated table-state directive contract for `watchlist_apply_table_state` (§7.3, Batch 3).

Backend validates the structured table-state directive (sort column & direction,
shown/hidden columns, tier filter, and reset flag) against the closed built-in
column whitelist and the caller's own personal custom columns. The frontend
MarketView table consumes this payload in Batch 3 Round 2.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from src.dalton.watchlist.custom_columns import (
    CUSTOM_REF_PREFIX,
    CustomColumnValidationError,
    validate_slug,
)

TABLE_BUILTIN_COLUMNS: frozenset[str] = frozenset(
    {
        "symbol_name",
        "tier",
        "price",
        "chg_1d",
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
        "pe_fy1",
        "pe_fy2",
        "eps_growth_fy2",
        "next_earnings",
        "peer_group",
        "tags",
    }
)

TABLE_SORTABLE_BUILTIN_COLUMNS: frozenset[str] = frozenset(
    {
        "symbol_name",
        "tier",
        "price",
        "chg_1d",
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
        "pe_fy1",
        "pe_fy2",
        "eps_growth_fy2",
        "next_earnings",
        "peer_group",
        "tags",
    }
)

# Alias mapping from metric field names to canonical frontend table column IDs
TABLE_COLUMN_ALIASES: dict[str, str] = {
    "position_52w": "range_52w",
}

NON_HIDEABLE_TABLE_COLUMNS: frozenset[str] = frozenset({"symbol_name"})
VALID_TIER_FILTERS: frozenset[str] = frozenset({"all", "core", "watch", "radar"})
VALID_SORT_DIRECTIONS: frozenset[str] = frozenset({"asc", "desc"})
TIER_FILTER_LABELS_ZH: dict[str, str] = {
    "all": "全部",
    "core": "核心",
    "watch": "跟踪",
    "radar": "雷达",
}


class WatchlistSortDirective(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    column: str
    direction: Literal["asc", "desc"]


class WatchlistTableStateDirective(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    sort: WatchlistSortDirective | None = None
    show_columns: list[str] | None = None
    hide_columns: list[str] | None = None
    tier_filter: Literal["all", "core", "watch", "radar"] | None = None
    reset: bool = False


def _validate_column_key(
    raw_key: Any,
    *,
    owned_custom_slugs: set[str],
    for_sort: bool = False,
) -> str:
    if not isinstance(raw_key, str) or not raw_key.strip():
        raise CustomColumnValidationError(
            "invalid_table_state",
            "列标识必须为非空字符串。",
        )
    key = raw_key.strip()
    # Canonicalize metric field aliases (e.g. position_52w -> range_52w) so table-state
    # directives uniformly emit frontend table column IDs across show/hide/sort.
    key = TABLE_COLUMN_ALIASES.get(key, key)
    allowed = TABLE_SORTABLE_BUILTIN_COLUMNS if for_sort else TABLE_BUILTIN_COLUMNS
    if key in allowed:
        return key
    if key.startswith(CUSTOM_REF_PREFIX):
        raw_slug = key[len(CUSTOM_REF_PREFIX) :]
        if ":" in raw_slug or "/" in raw_slug:
            raise CustomColumnValidationError(
                "cross_user_or_unknown_col_ref",
                f"不允许跨用户列标识 `{key}`，仅支持本人自定义列 `custom:<slug>`。",
            )
        slug = validate_slug(raw_slug)
        if slug not in owned_custom_slugs:
            raise CustomColumnValidationError(
                "cross_user_or_unknown_col_ref",
                f"自定义列 `custom:{slug}` 不存在或不属于当前用户，请先创建后再展示或排序。",
            )
        return f"{CUSTOM_REF_PREFIX}{slug}"
    if key in owned_custom_slugs:
        return f"{CUSTOM_REF_PREFIX}{key}"
    raise CustomColumnValidationError(
        "invalid_table_state",
        f"不支持的列标识 `{key}`。可用内置列：{', '.join(sorted(allowed))}，或本人自定义列 `custom:<slug>`。",
    )


def build_table_state_command(
    *,
    user_id: str,
    owned_custom_columns: Sequence[Mapping[str, Any]],
    sort_by: str | None = None,
    sort_dir: str | None = None,
    show_columns: Sequence[str] | None = None,
    hide_columns: Sequence[str] | None = None,
    tier_filter: str | None = None,
    reset: bool = False,
) -> dict[str, Any]:
    """Validate and construct the structured `watchlist_table_state` payload for the frontend."""
    uid = str(user_id or "").strip()
    if not uid:
        raise CustomColumnValidationError("invalid_user", "user_id 不能为空。")

    owned_slugs: set[str] = set()
    for col in owned_custom_columns:
        col_uid = str(col.get("user_id") or "").strip()
        if not col_uid or col_uid != uid:
            raise CustomColumnValidationError(
                "cross_user_or_unknown_col_ref",
                "不允许在表格状态指令中使用缺少所有者或属于其他用户的自定义列。",
            )
        slug = str(col.get("slug") or "").strip()
        if slug:
            owned_slugs.add(slug)

    if (
        sort_by is None
        and show_columns is None
        and hide_columns is None
        and tier_filter is None
        and not reset
    ):
        raise CustomColumnValidationError(
            "invalid_table_state",
            "请至少指定一项表格调整：sort_by（排序列）、show_columns（显示列）、hide_columns（隐藏列）、tier_filter（分档筛选）或 reset=True。",
        )

    sort_obj: WatchlistSortDirective | None = None
    if sort_by is not None:
        sort_col = _validate_column_key(
            sort_by,
            owned_custom_slugs=owned_slugs,
            for_sort=True,
        )
        eff_dir = str(sort_dir or "desc").strip().lower()
        if eff_dir not in VALID_SORT_DIRECTIONS:
            raise CustomColumnValidationError(
                "invalid_table_state",
                f"排序方向 `sort_dir` 仅支持 `asc`（升序）或 `desc`（降序），当前为 `{sort_dir}`。",
            )
        sort_obj = WatchlistSortDirective(
            column=sort_col,
            direction=eff_dir,  # type: ignore[arg-type]
        )
    elif sort_dir is not None:
        raise CustomColumnValidationError(
            "invalid_table_state",
            "指定 `sort_dir` 时必须同时提供 `sort_by` 排序列。",
        )

    norm_show: list[str] | None = None
    if show_columns is not None:
        if isinstance(show_columns, str) or not isinstance(show_columns, Sequence):
            raise CustomColumnValidationError(
                "invalid_table_state",
                "show_columns 必须为列标识数组。",
            )
        norm_show = list(
            dict.fromkeys(
                _validate_column_key(k, owned_custom_slugs=owned_slugs) for k in show_columns
            )
        )

    norm_hide: list[str] | None = None
    if hide_columns is not None:
        if isinstance(hide_columns, str) or not isinstance(hide_columns, Sequence):
            raise CustomColumnValidationError(
                "invalid_table_state",
                "hide_columns 必须为列标识数组。",
            )
        norm_hide = list(
            dict.fromkeys(
                _validate_column_key(k, owned_custom_slugs=owned_slugs) for k in hide_columns
            )
        )
        protected = sorted(set(norm_hide) & NON_HIDEABLE_TABLE_COLUMNS)
        if protected:
            raise CustomColumnValidationError(
                "invalid_table_state",
                f"固定首列 `{', '.join(protected)}` 不可隐藏。",
            )

    if norm_show and norm_hide:
        overlap = sorted(set(norm_show) & set(norm_hide))
        if overlap:
            raise CustomColumnValidationError(
                "invalid_table_state",
                f"以下列同时出现在 show_columns 与 hide_columns 中，存在冲突：{', '.join(overlap)}。",
            )

    norm_tier: Literal["all", "core", "watch", "radar"] | None = None
    if tier_filter is not None:
        tf = str(tier_filter).strip().lower()
        if tf not in VALID_TIER_FILTERS:
            raise CustomColumnValidationError(
                "invalid_table_state",
                f"分档筛选 `tier_filter` 仅支持 all / core / watch / radar，当前为 `{tier_filter}`。",
            )
        norm_tier = tf  # type: ignore[assignment]

    try:
        directive = WatchlistTableStateDirective(
            sort=sort_obj,
            show_columns=norm_show,
            hide_columns=norm_hide,
            tier_filter=norm_tier,
            reset=bool(reset),
        )
    except ValidationError as exc:
        raise CustomColumnValidationError("invalid_table_state", f"表格状态参数校验失败：{exc}") from exc

    summary_parts: list[str] = []
    if directive.reset:
        summary_parts.append("恢复默认表格布局")
    if directive.sort is not None:
        dir_zh = "升序" if directive.sort.direction == "asc" else "降序"
        summary_parts.append(f"按 {directive.sort.column} {dir_zh}排列")
    if directive.show_columns:
        summary_parts.append(f"显示列 {', '.join(directive.show_columns)}")
    if directive.hide_columns:
        summary_parts.append(f"隐藏列 {', '.join(directive.hide_columns)}")
    if directive.tier_filter is not None:
        summary_parts.append(f"筛选分档：{TIER_FILTER_LABELS_ZH[directive.tier_filter]}")

    return {
        "ok": True,
        "type": "watchlist_table_state",
        "version": 1,
        "table_state": directive.model_dump(mode="json"),
        "summary": "已生成表格状态指令：" + "；".join(summary_parts) + "。",
    }


__all__ = [
    "NON_HIDEABLE_TABLE_COLUMNS",
    "TABLE_BUILTIN_COLUMNS",
    "TABLE_COLUMN_ALIASES",
    "TABLE_SORTABLE_BUILTIN_COLUMNS",
    "TIER_FILTER_LABELS_ZH",
    "VALID_SORT_DIRECTIONS",
    "VALID_TIER_FILTERS",
    "WatchlistSortDirective",
    "WatchlistTableStateDirective",
    "build_table_state_command",
]
