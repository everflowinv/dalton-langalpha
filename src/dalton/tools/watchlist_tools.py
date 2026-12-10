# ruff: noqa: BLE001
"""Personal Watchlist chat tools (`watchlist_query_metrics`, `watchlist_create_custom_column`, `watchlist_apply_table_state`).

All three tools are mounted when ``allow_personal_watchlist`` is True and enforce
caller identity checks (non-empty non-system ``user_id``) so personal watchlist
data and custom columns stay isolated per user (§3.1, §6.4, §7.3).
``watchlist_manage_columns`` (Chief of Staff) edits the caller's own custom
columns and header presets through the same service functions the market page's
REST routes call.
"""

from __future__ import annotations

import json
import logging
import math
from typing import Any

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool
from pydantic import Field, ValidationError

from src.dalton.company_identity import is_company_system_user
from src.dalton.database import coverage as coverage_db
from src.dalton.watchlist.custom_columns import (
    CUSTOM_REF_PREFIX,
    MAX_SYMBOLS_PER_EVAL,
    CustomColumnNotFoundError,
    CustomColumnValidationError,
    _translate_pydantic_msg_zh,
    create_custom_column,
    delete_custom_column,
    list_custom_columns,
    update_custom_column,
)
from src.dalton.watchlist.metrics import WatchlistMetricsService
from src.dalton.watchlist.service import normalize_tickers_input
from src.dalton.watchlist.table_state import (
    TABLE_COLUMN_ALIASES,
    TABLE_SORTABLE_BUILTIN_COLUMNS,
    VALID_SORT_DIRECTIONS,
    VALID_TIER_FILTERS,
    build_table_state_command,
)
from src.dalton.watchlist.views import (
    WatchlistViewNotFoundError,
    WatchlistViewValidationError,
    create_watchlist_view,
    delete_watchlist_view,
    list_watchlist_views,
    update_watchlist_view,
)

logger = logging.getLogger(__name__)

_QUERY_DEFAULT_LIMIT = 20

_VALIDATION_HINTS: dict[str, str] = {
    "invalid_arguments": "请检查参数名称与数据类型（例如 formula_spec 为 JSON 对象、decimals 和 window_days 为整数、show_columns/hide_columns 为字符串数组）后重试。",
    "invalid_spec": "请检查 formula_spec 是否仅使用允许的节点类型（series_op / col_ref / const / binary_op），且不含未定义字段。",
    "ast_too_many_nodes": "请简化公式，将表达式树节点总数控制在 15 个以内。",
    "ast_too_deep": "请减少嵌套层级，将表达式树最大深度控制在 4 层以内。",
    "invalid_window_days": "请将 window_days 调整为 2 到 756 之间的整数（最多 3 个交易年）。",
    "too_many_benchmarks": "请将单个公式引用的外部基准标的数量控制在 3 个以内。",
    "invalid_benchmark": "rolling_corr / rolling_beta / relative_return / relative_rsi 必须提供合法的 benchmark 代码（如 \"TLT\"、\"SPY\"）；其余单序列算子不要传 benchmark。",
    "invalid_col_ref": "col_ref 的 ref 仅支持白名单内置数值列或本人已创建的 custom:<slug> 列。",
    "cross_user_or_unknown_col_ref": "仅可引用当前用户本人已创建的自定义列 custom:<slug>，请先创建被依赖列后再引用。",
    "circular_reference": "请移除自定义列之间的自身引用或循环引用。",
    "max_columns_exceeded": "当前自定义列已达 25 列上限，请先删除不再需要的列后再新建。",
    "duplicate_slug": "该 slug 已存在，请更换一个未使用的英文小写下划线标识重试。",
}


def _json_dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _handle_watchlist_tool_validation_error(exc: ValidationError) -> str:
    """Unified Chinese validation error handler for LangChain args_schema failures."""
    errors = exc.errors() if hasattr(exc, "errors") else []
    if not errors:
        return _json_dump(
            {
                "ok": False,
                "code": "invalid_arguments",
                "error": "工具参数校验失败，请检查参数类型与必填字段后重试。",
                "hint": _VALIDATION_HINTS["invalid_arguments"],
            }
        )
    messages: list[str] = []
    for err in errors[:3]:
        err_type = str(err.get("type") or "")
        loc_parts = [str(p) for p in (err.get("loc") or ())]
        loc = ".".join(loc_parts)
        msg = str(err.get("msg") or "格式不合法")
        messages.append(_translate_pydantic_msg_zh(err_type, loc, msg))
    return _json_dump(
        {
            "ok": False,
            "code": "invalid_arguments",
            "error": "；".join(messages),
            "hint": _VALIDATION_HINTS["invalid_arguments"],
        }
    )


def _require_watchlist_user(
    config: RunnableConfig | None,
) -> tuple[str | None, str | None]:
    """Verify caller identity from RunnableConfig; return ``(user_id, error_json)``."""
    configurable = (config or {}).get("configurable") or {}
    user_id = str(configurable.get("user_id") or "").strip()
    if not user_id:
        return None, _json_dump(
            {
                "ok": False,
                "code": "missing_user_id",
                "error": "缺少用户身份，无法访问个人关注列表。",
            }
        )
    if is_company_system_user(user_id):
        return None, _json_dump(
            {
                "ok": False,
                "code": "company_system_forbidden",
                "error": "个人关注列表与自定义列仅限用户本人读写。",
            }
        )
    return user_id, None


def build_watchlist_tools() -> list[BaseTool]:
    """Build Personal Watchlist chat tools."""

    @tool("watchlist_query_metrics")
    async def watchlist_query_metrics(
        tier: str | None = None,
        tickers: list[str] | str | None = None,
        tag: str | None = None,
        sort_by: str | None = None,
        sort_dir: str = "desc",
        limit: int = _QUERY_DEFAULT_LIMIT,
        include_custom_columns: bool = True,
        custom_column_slugs: list[str] | None = None,
        wait_for_cold: bool = True,
        *,
        config: RunnableConfig = None,
    ) -> str:
        """查询当前用户个人关注列表的行情、技术指标、一致预期估值与个人自定义指标列，并按条件筛选和排序。

        适用场景：
        - 统计问答与排名，例如「找出 14D RSI（14 日相对强弱指数）最低的 5 只跟踪档股票」「列出核心档今日涨幅前 10 的公司」「查看自定义列与 TLT 相关系数最高的标的」。
        - 同时返回全名单统计摘要（各档数量、14D RSI 最高/最低、今日领涨/领跌、近期财报日）与每只标的的自定义列计算结果。

        Args:
            tier: 按分档筛选，可选 `"all"`（全部，默认）、`"core"`（核心）、`"watch"`（跟踪）、`"radar"`（雷达）。
            tickers: 可选指定代码列表或逗号分隔字符串（如 `["NVDA", "0700.HK"]` 或 `"NVDA, AAPL"`）。
            tag: 可选个人标签筛选（精确匹配，不区分大小写）。
            sort_by: 可选排序列标识，支持内置列（`price`、`chg_1d`、`chg_1w`、`chg_1m`、`chg_3m`、`chg_ytd`、`chg_1y`、`range_52w`、`rsi_14d`、`rsi_30d`、`vol_ratio_5_20`、`market_cap`、`pe_fy1`、`pe_fy2`、`eps_growth_fy2`、`next_earnings`）或本人自定义列 `custom:<slug>`。
            sort_dir: 排序方向，`"desc"`（降序，默认）或 `"asc"`（升序）。
            limit: 返回明细行数上限（1..500，默认 20）。
            include_custom_columns: 是否计算并返回本人自定义指标列，默认 `True`。
            custom_column_slugs: 可选仅计算指定的自定义列标识列表（不含 `custom:` 前缀）。
            wait_for_cold: 缓存未命中时是否等待拉取完成，默认 `True`。

        Returns:
            包含筛选排序后的标的明细（含 `custom_columns` 数值）、自定义列定义列表与全名单摘要的 JSON 字符串。
        """
        norm_tier: str | None = None
        if tier is not None and str(tier).strip():
            t_low = str(tier).strip().lower()
            if t_low not in VALID_TIER_FILTERS:
                return _json_dump(
                    {
                        "ok": False,
                        "code": "invalid_tier",
                        "error": f"分档参数 tier 仅支持 all / core / watch / radar，当前为 `{tier}`。",
                    }
                )
            norm_tier = None if t_low == "all" else t_low

        norm_dir = str(sort_dir or "desc").strip().lower()
        if norm_dir not in VALID_SORT_DIRECTIONS:
            return _json_dump(
                {
                    "ok": False,
                    "code": "invalid_sort_dir",
                    "error": f"排序方向 sort_dir 仅支持 asc 或 desc，当前为 `{sort_dir}`。",
                }
            )

        if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= MAX_SYMBOLS_PER_EVAL):
            return _json_dump(
                {
                    "ok": False,
                    "code": "invalid_limit",
                    "error": f"limit 必须为 1..{MAX_SYMBOLS_PER_EVAL} 之间的整数。",
                }
            )

        user_id, err = _require_watchlist_user(config)
        if err is not None or user_id is None:
            return err or _json_dump({"ok": False, "code": "missing_user_id", "error": "缺少用户身份。"})

        requested_tickers = normalize_tickers_input(tickers) if tickers is not None else None
        norm_tag = str(tag or "").strip().lower() or None

        try:
            roster_rows = await coverage_db.list_coverage_rows(user_id)
        except Exception as exc:
            logger.warning("[WATCHLIST_TOOLS] list_coverage_rows failed: %s", exc)
            return _json_dump(
                {
                    "ok": False,
                    "code": "coverage_read_error",
                    "error": f"读取个人关注列表失败：{exc}",
                }
            )

        rows_by_ticker = {
            str(r["ticker"]).strip().upper(): r
            for r in roster_rows
            if isinstance(r, dict) and r.get("ticker")
        }

        candidate_tickers: list[str]
        if requested_tickers is not None:
            candidate_tickers = requested_tickers
        else:
            candidate_tickers = list(rows_by_ticker.keys())

        filtered_tickers: list[str] = []
        for sym in candidate_tickers:
            row = rows_by_ticker.get(sym)
            if norm_tier is not None:
                row_tier = str((row or {}).get("tier") or "").strip().lower()
                if row_tier != norm_tier:
                    continue
            if norm_tag is not None:
                raw_tags = (row or {}).get("tags") or []
                lower_tags = {str(t).strip().lower() for t in raw_tags if str(t).strip()}
                if norm_tag not in lower_tags:
                    continue
            filtered_tickers.append(sym)

        if len(filtered_tickers) > MAX_SYMBOLS_PER_EVAL:
            return _json_dump(
                {
                    "ok": False,
                    "code": "too_many_symbols",
                    "error": f"单次指标查询标的数为 {len(filtered_tickers)}，超过上限 {MAX_SYMBOLS_PER_EVAL} 只，请按分档或标签缩小范围。",
                }
            )

        try:
            metrics_res = await WatchlistMetricsService().get_metrics_for_user(
                user_id,
                symbols=filtered_tickers,
                wait_for_cold=bool(wait_for_cold),
                include_valuation=True,
                include_custom_columns=bool(include_custom_columns),
                custom_column_slugs=custom_column_slugs,
            )
        except Exception as exc:
            logger.warning("[WATCHLIST_TOOLS] get_metrics_for_user failed: %s", exc)
            return _json_dump(
                {
                    "ok": False,
                    "code": "metrics_query_error",
                    "error": f"查询关注列表指标失败：{exc}",
                }
            )

        items_map: dict[str, dict[str, Any]] = metrics_res.get("items") or {}
        custom_meta: list[dict[str, Any]] = metrics_res.get("custom_columns") or []
        owned_slugs = {str(c["slug"]) for c in custom_meta if isinstance(c, dict) and c.get("slug")}

        # Validate sort_by if specified (canonical table column ID; map range_52w -> position_52w ONLY on value lookup)
        sort_custom_slug: str | None = None
        sort_builtin_col: str | None = None
        if sort_by is not None and str(sort_by).strip():
            sb = str(sort_by).strip()
            sb = TABLE_COLUMN_ALIASES.get(sb, sb)
            if sb.startswith(CUSTOM_REF_PREFIX):
                slug = sb[len(CUSTOM_REF_PREFIX) :]
                if slug not in owned_slugs:
                    return _json_dump(
                        {
                            "ok": False,
                            "code": "cross_user_or_unknown_col_ref",
                            "error": f"排序列 `custom:{slug}` 不存在或不属于当前用户。",
                        }
                    )
                sort_custom_slug = slug
            elif sb in owned_slugs:
                sort_custom_slug = sb
            elif sb in TABLE_SORTABLE_BUILTIN_COLUMNS:
                sort_builtin_col = sb
            else:
                return _json_dump(
                    {
                        "ok": False,
                        "code": "invalid_sort_by",
                        "error": f"不支持按 `{sb}` 排序。可选内置列：{', '.join(sorted(TABLE_SORTABLE_BUILTIN_COLUMNS))}，或本人自定义列 `custom:<slug>`。",
                    }
                )

        assembled_rows: list[dict[str, Any]] = []
        for sym in filtered_tickers:
            item = items_map.get(sym) or {}
            cov = rows_by_ticker.get(sym) or {}
            assembled_rows.append(
                {
                    "ticker": sym,
                    "name": cov.get("name") or sym,
                    "tier": cov.get("tier"),
                    "tags": list(cov.get("tags") or []),
                    "peer_group": cov.get("peer_group"),
                    "is_private": bool(item.get("is_private", cov.get("is_private", False))),
                    "status": item.get("status"),
                    "price": item.get("price"),
                    "currency": item.get("currency"),
                    "chg_1d": item.get("chg_1d"),
                    "chg_1w": item.get("chg_1w"),
                    "chg_1m": item.get("chg_1m"),
                    "chg_3m": item.get("chg_3m"),
                    "chg_ytd": item.get("chg_ytd"),
                    "chg_1y": item.get("chg_1y"),
                    "high_52w": item.get("high_52w"),
                    "low_52w": item.get("low_52w"),
                    "position_52w": item.get("position_52w"),
                    "rsi_14d": item.get("rsi_14d"),
                    "rsi_30d": item.get("rsi_30d"),
                    "vol_ratio_5_20": item.get("vol_ratio_5_20"),
                    "market_cap": item.get("market_cap"),
                    "pe_fy1": item.get("pe_fy1"),
                    "pe_fy2": item.get("pe_fy2"),
                    "eps_growth_fy2": item.get("eps_growth_fy2"),
                    "next_earnings": item.get("next_earnings"),
                    "custom_columns": dict(item.get("custom_columns") or {}),
                }
            )

        if sort_custom_slug is not None or sort_builtin_col is not None:
            reverse = norm_dir == "desc"

            def _extract_sort_val(row_obj: dict[str, Any]) -> Any:
                if sort_custom_slug is not None:
                    return (row_obj.get("custom_columns") or {}).get(sort_custom_slug)
                if sort_builtin_col == "symbol_name":
                    return row_obj.get("ticker")
                if sort_builtin_col == "range_52w":
                    return row_obj.get("position_52w")
                if sort_builtin_col == "tags":
                    raw_tags = row_obj.get("tags") or []
                    joined = ", ".join(str(t) for t in raw_tags if str(t).strip())
                    return joined or None
                return row_obj.get(sort_builtin_col or "")

            non_null: list[tuple[Any, str, dict[str, Any]]] = []
            null_rows: list[dict[str, Any]] = []
            for row_obj in assembled_rows:
                v = _extract_sort_val(row_obj)
                if v is None or (isinstance(v, float) and not math.isfinite(v)):
                    null_rows.append(row_obj)
                else:
                    non_null.append((v, str(row_obj["ticker"]), row_obj))
            non_null.sort(key=lambda pair: (pair[0], pair[1]), reverse=reverse)
            assembled_rows = [pair[2] for pair in non_null] + null_rows

        return _json_dump(
            {
                "ok": True,
                "total_matched": len(assembled_rows),
                "returned_count": min(len(assembled_rows), limit),
                "rows": assembled_rows[:limit],
                "custom_columns": [
                    {
                        "column_id": c.get("column_id"),
                        "slug": c.get("slug"),
                        "column_key": f"{CUSTOM_REF_PREFIX}{c.get('slug')}",
                        "label": c.get("label"),
                        "description": c.get("description"),
                        "format_type": c.get("format_type"),
                        "decimals": c.get("decimals"),
                    }
                    for c in custom_meta
                ],
                "custom_columns_error": metrics_res.get("custom_columns_error"),
                "pending_symbols": metrics_res.get("pending_symbols") or [],
                "pending_benchmark_symbols": metrics_res.get("pending_benchmark_symbols") or [],
                "summary": metrics_res.get("summary") or {},
                "as_of": metrics_res.get("as_of"),
            }
        )

    @tool("watchlist_create_custom_column")
    async def watchlist_create_custom_column(
        slug: str,
        label: str,
        formula_spec: dict[str, Any],
        description: str | None = None,
        format_type: str = "number",
        decimals: int = 2,
        *,
        config: RunnableConfig = None,
    ) -> str:
        """为当前用户新建一列个人自定义指标列，使用结构化 JSON（通用数据交换格式）表达式树定义计算逻辑。

        支持的计算节点（仅接收以下 4 种结构化对象，禁止填写未知字段或字符串公式）：
        1. `series_op`（行情序列算子）：`{"kind": "series_op", "op": "<算子>", "window_days": <2..756>, "benchmark": "<代码，仅基准算子填写>"}`
           - 需要 `benchmark`（外部基准标的）的算子：`rolling_corr`（滚动相关系数）、`rolling_beta`（滚动贝塔系数）、`relative_return`（相对涨跌幅，百分点）、`relative_rsi`（标的与基准比值的相对强弱指数）。
           - 单标的算子（不传 `benchmark`）：`sma_deviation`（相对简单均线偏离百分比）、`ema_deviation`（相对指数均线偏离百分比）、`drawdown_from_high`（距窗口高点回撤百分比）、`rebound_from_low`（距窗口低点反弹百分比）、`realized_volatility`（年化已实现波动率百分比）、`volume_ratio`（短期均量与窗口均量之比）。
        2. `col_ref`（引用已有列）：`{"kind": "col_ref", "ref": "<列标识>"}`，支持内置数值列（`price`、`chg_1d`、`chg_1w`、`chg_1m`、`chg_3m`、`chg_ytd`、`chg_1y`、`high_52w`、`low_52w`、`position_52w`、`rsi_14d`、`rsi_30d`、`vol_ratio_5_20`、`market_cap`、`pe_fy1`、`pe_fy2`、`eps_growth_fy2`）或本人已创建的自定义列 `custom:<slug>`。
        3. `const`（常量）：`{"kind": "const", "value": <有限数字，绝对值不超过 1e12>}`。
        4. `binary_op`（二元四则运算）：`{"kind": "binary_op", "op": "add" | "sub" | "mul" | "div", "left": <节点>, "right": <节点>}`（除数为 0 时输出空值）。

        规则上限：单列节点总数不超过 15、嵌套深度不超过 4、`window_days` 范围为 2..756、外部基准标的数不超过 3、每人最多保存 25 列，且不允许循环引用或跨用户引用。

        常用示例：
        - 示例 1（与 TLT 过去 252 个交易日的相关系数）：
          `slug="corr_tlt_252d"`, `label="TLT 252日相关性"`, `format_type="number"`, `decimals=2`,
          `formula_spec={"kind": "series_op", "op": "rolling_corr", "window_days": 252, "benchmark": "TLT"}`
        - 示例 2（距 52 周高点回撤）：
          `slug="dd_52w_high"`, `label="距52周高点回撤"`, `format_type="percent"`, `decimals=1`,
          `formula_spec={"kind": "series_op", "op": "drawdown_from_high", "window_days": 252}`
        - 示例 3（1 个月涨跌幅减去与 SPY 21 日相对收益）：
          `formula_spec={"kind": "binary_op", "op": "sub", "left": {"kind": "col_ref", "ref": "chg_1m"}, "right": {"kind": "series_op", "op": "relative_return", "window_days": 21, "benchmark": "SPY"}}`

        Args:
            slug: 列唯一标识（小写字母开头，仅含小写字母、数字和下划线，长度 1..64）。
            label: 表格表头显示名称（1..64 字符）。
            formula_spec: 结构化 JSON 表达式树字典。
            description: 可选中文口径说明（不超过 500 字符）。
            format_type: 展示格式，可选 `"number"`（数值，默认）、`"percent"`（百分比）、`"ratio"`（比率）、`"multiple"`（倍数）、`"currency"`（金额）。
            decimals: 小数位数（0..4，默认 2）。

        Returns:
            创建成功返回列定义与 `column_key`（`custom:<slug>`）；校验失败返回可读中文原因与修改提示，可直接修正后重试。
        """
        user_id, err = _require_watchlist_user(config)
        if err is not None or user_id is None:
            return err or _json_dump({"ok": False, "code": "missing_user_id", "error": "缺少用户身份。"})

        try:
            created = await create_custom_column(
                user_id,
                slug=slug,
                label=label,
                formula_spec=formula_spec,
                description=description,
                format_type=format_type,
                decimals=decimals,
            )
        except CustomColumnValidationError as exc:
            return _json_dump(
                {
                    "ok": False,
                    "code": exc.code,
                    "error": exc.message,
                    "hint": _VALIDATION_HINTS.get(
                        exc.code,
                        "请根据错误原因修正参数或 formula_spec 后重试。",
                    ),
                }
            )
        except Exception as exc:
            logger.warning("[WATCHLIST_TOOLS] create_custom_column failed: %s", exc)
            return _json_dump(
                {
                    "ok": False,
                    "code": "create_custom_column_error",
                    "error": f"创建自定义指标列失败：{exc}",
                }
            )

        col_key = f"{CUSTOM_REF_PREFIX}{created['slug']}"
        return _json_dump(
            {
                "ok": True,
                "column": created,
                "column_key": col_key,
                "message": f"已创建个人自定义指标列「{created['label']}」（标识 `{col_key}`）。",
            }
        )

    @tool("watchlist_apply_table_state")
    async def watchlist_apply_table_state(
        sort_by: str | None = None,
        sort_dir: str | None = None,
        show_columns: list[str] | None = None,
        hide_columns: list[str] | None = None,
        tier_filter: str | None = None,
        reset: bool = False,
        *,
        config: RunnableConfig = None,
    ) -> str:
        """生成经后端校验的关注列表表格状态指令，用于按对话要求排序、显示或隐藏列以及切换分档筛选。

        适用场景：
        - 「按 14D RSI 升序排列，只看跟踪档」-> `sort_by="rsi_14d"`, `sort_dir="asc"`, `tier_filter="watch"`
        - 「把刚建的 TLT 252日相关性列显示出来并按它降序排」-> `show_columns=["custom:corr_tlt_252d"]`, `sort_by="custom:corr_tlt_252d"`, `sort_dir="desc"`
        - 「隐藏 3M 涨跌和量比列」-> `hide_columns=["chg_3m", "vol_ratio_5_20"]`
        - 「恢复默认表格视图」-> `reset=True`

        Args:
            sort_by: 排序列标识，支持内置表格列（`symbol_name`、`tier`、`price`、`chg_1d`、`chg_1w`、`chg_1m`、`chg_3m`、`chg_ytd`、`chg_1y`、`range_52w`、`rsi_14d`、`rsi_30d`、`vol_ratio_5_20`、`market_cap`、`pe_fy1`、`pe_fy2`、`eps_growth_fy2`、`next_earnings`、`peer_group`）或本人已创建的自定义列 `custom:<slug>`。
            sort_dir: 排序方向，`"asc"`（升序）或 `"desc"`（降序，提供 `sort_by` 时默认 `"desc"`）。
            show_columns: 需要显示的列标识列表（内置表格列或本人 `custom:<slug>`）。
            hide_columns: 需要隐藏的列标识列表（固定首列 `symbol_name` 不可隐藏，且不可与 `show_columns` 重复）。
            tier_filter: 分档筛选，可选 `"all"`（全部）、`"core"`（核心）、`"watch"`（跟踪）、`"radar"`（雷达）。
            reset: 是否先恢复默认表格布局再应用其余改动，默认 `False`。

        Returns:
            包含 `type="watchlist_table_state"` 与 `table_state` 的结构化 JSON 指令；校验失败返回可读中文原因。
        """
        user_id, err = _require_watchlist_user(config)
        if err is not None or user_id is None:
            return err or _json_dump({"ok": False, "code": "missing_user_id", "error": "缺少用户身份。"})

        try:
            owned_columns = await list_custom_columns(user_id)
        except Exception as exc:
            logger.debug("[WATCHLIST_TOOLS] list_custom_columns fallback empty for table_state: %s", exc)
            owned_columns = []

        try:
            directive = build_table_state_command(
                user_id=user_id,
                owned_custom_columns=owned_columns,
                sort_by=sort_by,
                sort_dir=sort_dir,
                show_columns=show_columns,
                hide_columns=hide_columns,
                tier_filter=tier_filter,
                reset=reset,
            )
        except CustomColumnValidationError as exc:
            return _json_dump(
                {
                    "ok": False,
                    "code": exc.code,
                    "error": exc.message,
                }
            )
        return _json_dump(directive)

    watchlist_query_metrics.handle_validation_error = _handle_watchlist_tool_validation_error
    watchlist_create_custom_column.handle_validation_error = _handle_watchlist_tool_validation_error
    watchlist_apply_table_state.handle_validation_error = _handle_watchlist_tool_validation_error

    return [
        watchlist_query_metrics,
        watchlist_create_custom_column,
        watchlist_apply_table_state,
    ]


#: Stands for an omitted ``description``, so an explicit ``null`` clears it as the web PATCH does.
_UNSET = "\x00unset"

_COLUMN_FIELDS = ("column_id", "slug", "label", "description", "format_type", "decimals", "formula_spec")
_PRESET_FIELDS = ("view_id", "name", "is_default", "columns", "view_state")


def _pick_column(columns: list[dict[str, Any]], ref: str | None) -> dict[str, Any] | None:
    """Find an owned custom column by ``column_id``, ``slug`` or ``custom:<slug>``."""
    key = str(ref or "").strip()
    key = key.removeprefix(CUSTOM_REF_PREFIX)
    return next(
        (c for c in columns if key and key in (str(c.get("column_id")), str(c.get("slug")))),
        None,
    )


def _pick_preset(presets: list[dict[str, Any]], ref: str | None) -> dict[str, Any] | None:
    """Find an owned header preset by ``view_id`` or exact name."""
    key = str(ref or "").strip()
    return next(
        (p for p in presets if key and key in (str(p.get("view_id")), str(p.get("name")))),
        None,
    )


def build_watchlist_settings_tools() -> list[BaseTool]:
    """Build the Chief of Staff tool that edits personal custom columns and header presets."""

    @tool("watchlist_manage_columns")
    async def watchlist_manage_columns(
        action: str,
        column: str | None = None,
        preset: str | None = None,
        name: str | None = None,
        label: str | None = None,
        description: str | None = None,
        format_type: str | None = None,
        decimals: int | None = None,
        formula_spec: dict[str, Any] | None = None,
        columns: list[str] | None = None,
        view_state: dict[str, Any] | None = None,
        is_default: bool | None = None,
        *,
        config: RunnableConfig = None,
    ) -> str:
        """查看或修改当前用户关注列表的自定义指标列与表头预设，与行情中心「关注列表」页面保存的是同一份设置，改动立即生效。新建自定义列用 `watchlist_create_custom_column`。

        Args:
            action: `"list"` 列出本人的自定义列与表头预设；`"update_column"` 修改一列（只改传入的字段）；`"delete_column"` 删除一列（删除后同步从各表头预设中移除该列；若被其他自定义列引用则无法删除）；`"create_preset"` 新建预设；`"update_preset"` 修改预设（只改传入的字段）；`"delete_preset"` 删除预设。
            column: `update_column` / `delete_column` 的目标列：`column_id`（列 ID）、`slug`（列标识）或 `custom:<slug>`。
            preset: `update_preset` / `delete_preset` 的目标表头预设：`view_id`（预设 ID）或预设名称。
            name: `create_preset` 的预设名称（必填），或 `update_preset` 的新名称。
            label: `update_column` 的新表头名称。
            description: `update_column` 的新口径说明；传 `null` 清空。
            format_type: `update_column` 的展示格式：`number`（数值）、`percent`（百分比）、`ratio`（比率）、`multiple`（倍数）、`currency`（货币）。
            decimals: `update_column` 的小数位数（0 到 4）。
            formula_spec: `update_column` 的新公式，写法同 `watchlist_create_custom_column`。
            columns: 预设包含的列及其从左到右的顺序（内置列标识或 `custom:<slug>`，最多 45 列）；`create_preset` 必填。调整列顺序时，传入按新顺序排列的完整列表。
            view_state: 预设的表格状态，可含 `tier_filter`（分档筛选：`all` 全部、`core` 核心、`watch` 跟踪、`radar` 雷达）、`sort_field`（排序列）、`sort_dir`（排序方向：`asc` 升序、`desc` 降序）、`grouped_by_tier`（是否按分档分组）、`holdings_only`（是否只看持仓）。
            is_default: 是否设为默认预设（同一时间只有一套默认预设）。

        Returns:
            `list` 返回 `custom_columns` 与 `presets`；其他操作返回改动后的列或预设。在页面上切换到某套预设由用户在「表头预设」菜单操作；要在对话中让当前表格显示或隐藏这些列，用 `watchlist_apply_table_state`。
        """
        user_id, err = _require_watchlist_user(config)
        if err is not None or user_id is None:
            return err or _json_dump({"ok": False, "code": "missing_user_id", "error": "缺少用户身份。"})

        act = str(action or "").strip().lower()
        try:
            if act == "list":
                owned_cols = await list_custom_columns(user_id)
                presets = await list_watchlist_views(user_id)
                return _json_dump(
                    {
                        "ok": True,
                        "custom_columns": [{k: c.get(k) for k in _COLUMN_FIELDS} for c in owned_cols],
                        "presets": [{k: p.get(k) for k in _PRESET_FIELDS} for p in presets],
                    }
                )
            if act in ("update_column", "delete_column"):
                target = _pick_column(await list_custom_columns(user_id), column)
                if target is None:
                    return _json_dump(
                        {
                            "ok": False,
                            "code": "column_not_found",
                            "error": f"未找到本人的自定义列 `{column}`，请先用 action=\"list\" 查看。",
                        }
                    )
                if act == "delete_column":
                    return _json_dump(await delete_custom_column(user_id, str(target["column_id"])))
                description_set = description != _UNSET
                updated = await update_custom_column(
                    user_id,
                    str(target["column_id"]),
                    label=label,
                    description=description if description_set else None,
                    description_set=description_set,
                    format_type=format_type,
                    decimals=decimals,
                    formula_spec=formula_spec,
                )
                return _json_dump({"ok": True, "column": {k: updated.get(k) for k in _COLUMN_FIELDS}})
            if act == "create_preset":
                created = await create_watchlist_view(
                    user_id,
                    name=name or "",
                    columns=columns or [],
                    view_state=view_state,
                    is_default=bool(is_default),
                )
                return _json_dump({"ok": True, "preset": {k: created.get(k) for k in _PRESET_FIELDS}})
            if act in ("update_preset", "delete_preset"):
                target = _pick_preset(await list_watchlist_views(user_id), preset)
                if target is None:
                    return _json_dump(
                        {
                            "ok": False,
                            "code": "preset_not_found",
                            "error": f"未找到本人的表头预设 `{preset}`，请先用 action=\"list\" 查看。",
                        }
                    )
                if act == "delete_preset":
                    return _json_dump(await delete_watchlist_view(user_id, str(target["view_id"])))
                updated = await update_watchlist_view(
                    user_id,
                    str(target["view_id"]),
                    name=name,
                    columns=columns,
                    view_state=view_state,
                    is_default=is_default,
                )
                return _json_dump({"ok": True, "preset": {k: updated.get(k) for k in _PRESET_FIELDS}})
        except (
            CustomColumnValidationError,
            CustomColumnNotFoundError,
            WatchlistViewValidationError,
            WatchlistViewNotFoundError,
        ) as exc:
            return _json_dump({"ok": False, "code": exc.code, "error": exc.message})
        except Exception:
            logger.warning("[WATCHLIST_TOOLS] watchlist_manage_columns %s failed", act, exc_info=True)
            return _json_dump(
                {"ok": False, "code": "watchlist_settings_error", "error": "修改关注列表设置失败，请稍后再试。"}
            )
        return _json_dump(
            {
                "ok": False,
                "code": "invalid_action",
                "error": f"不支持的 action `{action}`，可选 list、update_column、delete_column、create_preset、update_preset、delete_preset。",
            }
        )

    watchlist_manage_columns.handle_validation_error = _handle_watchlist_tool_validation_error

    class _ManageColumnsArgs(watchlist_manage_columns.args_schema):  # type: ignore[name-defined,misc]
        description: str | None = Field(default_factory=lambda: _UNSET)

    watchlist_manage_columns.args_schema = _ManageColumnsArgs
    return [watchlist_manage_columns]


__all__ = ["build_watchlist_settings_tools", "build_watchlist_tools"]
