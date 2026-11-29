"""Strongly-typed closed JSON AST engine and per-user CRUD store for Personal Watchlist custom columns (§6.4).

Design invariants:
- Accepts ONLY the closed Pydantic strict-mode AST union (`series_op`, `col_ref`, `const`, `binary_op`)
  with `extra="forbid"`. Zero string formula parsing, zero `eval`/`exec`, zero dynamic imports or
  attribute reflection, zero file or network access inside the interpreter.
- Hard resource & complexity limits (§6.4 #2):
  - AST nodes <= 15 (enforced early during iterative raw-dict pre-scan)
  - AST nesting depth <= 4 (enforced early during iterative raw-dict pre-scan)
  - `window_days` in [2, 756]
  - Distinct external benchmarks per formula <= 3
  - Custom columns per user <= 25
  - Symbols per evaluation batch <= 500
  - Total evaluation timeout <= 2.0 seconds (bounded work + pre/post-op deadline checks + worker thread)
- Strict per-user isolation: all CRUD, DAG cycle detection, and evaluation require every column's
  `user_id` to match the caller's `user_id`.
- Cache key privacy & freshness boundary (§6.4 #3):
  - Custom column values are NEVER shared across users (in-process bounded TTL cache only; no
    write-only Redis path).
  - Cache key binds `(user_id, effective_spec_hash_with_dep_formulas_and_decimals, symbol, provider,
    price_treatment, input_version)`.
  - Formulas referencing live quote / valuation built-in columns (directly or transitively) are
    NEVER cached and are synthesized live in memory on every evaluation.
  - Dependent custom columns exchange unrounded floating-point values along the DAG; display
    `decimals` rounding is applied only on final output.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Annotated, Any, Literal, Union
from zoneinfo import ZoneInfo

import numpy as np
from psycopg.rows import dict_row
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from src.dalton.company_identity import is_company_system_user
from src.dalton.watchlist.indicators import (
    _bar_close,
    _bar_date,
    _bar_high,
    _bar_low,
    _bar_volume,
    _to_float,
    exchange_timezone_for_symbol,
    wilder_rsi,
)
from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Hard resource & complexity limits (§6.4 #2)
# ---------------------------------------------------------------------------
MAX_AST_NODES = 15
MAX_AST_DEPTH = 4
MIN_WINDOW_DAYS = 2
MAX_WINDOW_DAYS = 756
MAX_BENCHMARKS_PER_FORMULA = 3
MAX_CUSTOM_COLUMNS_PER_USER = 25
MAX_SYMBOLS_PER_EVAL = 500
MAX_EVAL_TIMEOUT_SECONDS = 2.0
MAX_BARS_PER_SERIES = 2000
CONST_ABS_LIMIT = 1e12
CONST_INT_ABS_LIMIT = int(CONST_ABS_LIMIT)
DIV_ZERO_EPSILON = 1e-12
CUSTOM_COL_CACHE_TTL_SECONDS = 4 * 3600  # 4 hours (aligned with daily bars TTL)
CUSTOM_COL_CACHE_MAX_ENTRIES = 10_000
STANDARD_WINDOW_MAX_DAYS = 252

# ---------------------------------------------------------------------------
# Closed whitelists
# ---------------------------------------------------------------------------
BENCHMARK_SERIES_OPS: frozenset[str] = frozenset(
    {
        "rolling_corr",
        "rolling_beta",
        "relative_return",
        "relative_rsi",
    }
)
SINGLE_SERIES_OPS: frozenset[str] = frozenset(
    {
        "sma_deviation",
        "ema_deviation",
        "drawdown_from_high",
        "rebound_from_low",
        "realized_volatility",
        "volume_ratio",
    }
)
ALLOWED_SERIES_OPS: frozenset[str] = BENCHMARK_SERIES_OPS | SINGLE_SERIES_OPS
ALLOWED_BINARY_OPS: frozenset[str] = frozenset({"add", "sub", "mul", "div"})
ALLOWED_FORMAT_TYPES: frozenset[str] = frozenset(
    {"number", "percent", "ratio", "multiple", "currency"}
)

# Built-in numeric columns strictly derived from public market quotes/bars.
PURE_MARKET_BUILTIN_COLUMNS: frozenset[str] = frozenset(
    {
        "price",
        "chg_1d",
        "chg_1w",
        "chg_1m",
        "chg_3m",
        "chg_ytd",
        "chg_1y",
        "high_52w",
        "low_52w",
        "position_52w",
        "rsi_14d",
        "rsi_30d",
        "vol_ratio_5_20",
    }
)
# Built-in numeric columns that may incorporate user-row overrides (e.g. aliases.adr_ratio / extra.market_cap).
USER_ENRICHED_BUILTIN_COLUMNS: frozenset[str] = frozenset(
    {
        "market_cap",
        "pe_fy1",
        "pe_fy2",
        "eps_growth_fy2",
    }
)
BUILTIN_NUMERIC_COLUMNS: frozenset[str] = (
    PURE_MARKET_BUILTIN_COLUMNS | USER_ENRICHED_BUILTIN_COLUMNS
)
# Built-in columns derived from live quotes or dynamic valuations: formulas referencing
# any of these (directly or via custom-column dependencies) bypass the cache and synthesize
# live in memory so quote/valuation updates never return stale cached values (§6.4 #3).
LIVE_OR_VALUATION_BUILTIN_COLUMNS: frozenset[str] = BUILTIN_NUMERIC_COLUMNS

CUSTOM_REF_PREFIX = "custom:"
_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_BENCHMARK_RE = re.compile(r"^[A-Z0-9^][A-Z0-9._^-]{0,19}$")

# Thread-safe bounded in-process TTL LRU cache for evaluated unrounded custom column values:
# cache_key -> (monotonic_ts, unrounded_float_val). No write-only Redis path.
_CUSTOM_COL_VALUE_CACHE: OrderedDict[str, tuple[float, float]] = OrderedDict()
_CUSTOM_COL_CACHE_LOCK = threading.Lock()


def _evict_expired_cache_entries_locked(now_m: float, *, max_scan: int = 256) -> None:
    """Purge expired entries from the oldest side of the LRU cache (caller holds lock)."""
    scanned = 0
    while _CUSTOM_COL_VALUE_CACHE and scanned < max_scan:
        oldest_key, (ts, _val) = next(iter(_CUSTOM_COL_VALUE_CACHE.items()))
        if (now_m - ts) >= CUSTOM_COL_CACHE_TTL_SECONDS:
            _CUSTOM_COL_VALUE_CACHE.popitem(last=False)
            scanned += 1
        else:
            break
    if len(_CUSTOM_COL_VALUE_CACHE) > CUSTOM_COL_CACHE_MAX_ENTRIES:
        # Sweep all expired keys before evicting live LRU entries
        expired = [
            k
            for k, (ts, _v) in _CUSTOM_COL_VALUE_CACHE.items()
            if (now_m - ts) >= CUSTOM_COL_CACHE_TTL_SECONDS
        ]
        for k in expired:
            _CUSTOM_COL_VALUE_CACHE.pop(k, None)
        while len(_CUSTOM_COL_VALUE_CACHE) > CUSTOM_COL_CACHE_MAX_ENTRIES:
            _CUSTOM_COL_VALUE_CACHE.popitem(last=False)


def _cache_get(cache_key: str, now_m: float) -> float | None:
    with _CUSTOM_COL_CACHE_LOCK:
        hit = _CUSTOM_COL_VALUE_CACHE.get(cache_key)
        if hit is None:
            return None
        ts, val = hit
        if (now_m - ts) >= CUSTOM_COL_CACHE_TTL_SECONDS:
            _CUSTOM_COL_VALUE_CACHE.pop(cache_key, None)
            return None
        _CUSTOM_COL_VALUE_CACHE.move_to_end(cache_key)
        return val


class _PublishDecisionGate:
    """Single shared commit-vs-timeout decision gate between worker cache publish and async timeout.

    Guarantees mutual exclusion on the outcome of an async custom-column evaluation:
    - If ``try_commit`` wins first (``pending -> committed``), the batch is written to
      ``_CUSTOM_COL_VALUE_CACHE`` and the async caller returns the committed result
      (never raising ``CustomColumnTimeoutError``).
    - If ``try_timeout`` wins first (``pending -> timed_out``), the worker is strictly
      forbidden from writing any entry to ``_CUSTOM_COL_VALUE_CACHE`` and the async caller
      raises ``CustomColumnTimeoutError``.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: str = "pending"

    def try_timeout(self) -> bool:
        """Attempt to claim timeout. Returns True iff timeout won (blocking future commits)."""
        with self._lock:
            if self._state == "pending":
                self._state = "timed_out"
                return True
            return self._state == "timed_out"

    def is_timed_out(self) -> bool:
        with self._lock:
            return self._state == "timed_out"

    def try_commit(self, *, deadline: float | None = None) -> tuple[bool, float]:
        """Atomically evaluate deadline and claim commit. Returns ``(won, commit_now)``."""
        with self._lock:
            commit_now = time.monotonic()
            if self._state == "timed_out":
                return False, commit_now
            if self._state == "committed":
                return True, commit_now
            if deadline is not None and commit_now > deadline:
                self._state = "timed_out"
                return False, commit_now
            self._state = "committed"
            return True, commit_now


def _consume_background_worker_exception(task: asyncio.Future[Any]) -> None:
    """Silently retrieve any exception from an abandoned timed-out worker task."""
    if task.cancelled():
        return
    try:
        task.exception()
    except Exception:
        pass


def _cache_put_many(
    entries: Mapping[str, float],
    now_m: float | None = None,
    *,
    deadline: float | None = None,
    publish_gate: _PublishDecisionGate | None = None,
) -> None:
    """Atomically verify deadline/gate and publish an entire batch under ``_CUSTOM_COL_CACHE_LOCK``.

    All eviction and staging occur BEFORE the single commit-or-timeout decision so a timeout
    guarantees strictly zero entries from ``entries`` are written to ``_CUSTOM_COL_VALUE_CACHE``.
    When ``publish_gate`` is supplied, the commit-vs-timeout decision is shared with the async
    caller so commit-wins always returns the result and timeout-wins strictly forbids writes.
    """
    if not entries:
        return
    with _CUSTOM_COL_CACHE_LOCK:
        locked_now = time.monotonic()
        if (publish_gate is not None and publish_gate.is_timed_out()) or (
            deadline is not None and locked_now > deadline
        ):
            if publish_gate is not None:
                publish_gate.try_timeout()
            raise CustomColumnTimeoutError()
        eff_now = locked_now if now_m is None else now_m
        _evict_expired_cache_entries_locked(eff_now)
        staged = [(k, (eff_now, v)) for k, v in entries.items()]
        # Single atomic commit-or-timeout decision after eviction & staging, before mutating cache
        if publish_gate is not None:
            committed, commit_now = publish_gate.try_commit(deadline=deadline)
            if not committed:
                raise CustomColumnTimeoutError()
        else:
            commit_now = time.monotonic()
            if deadline is not None and commit_now > deadline:
                raise CustomColumnTimeoutError()
        if now_m is None:
            eff_now = commit_now
            staged = [(k, (eff_now, v)) for k, (_ts, v) in staged]
        for k, entry in staged:
            _CUSTOM_COL_VALUE_CACHE[k] = entry
            _CUSTOM_COL_VALUE_CACHE.move_to_end(k)
        while len(_CUSTOM_COL_VALUE_CACHE) > CUSTOM_COL_CACHE_MAX_ENTRIES:
            _CUSTOM_COL_VALUE_CACHE.popitem(last=False)


def _clear_custom_column_cache_for_tests() -> None:
    with _CUSTOM_COL_CACHE_LOCK:
        _CUSTOM_COL_VALUE_CACHE.clear()


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------
class CustomColumnValidationError(ValueError):
    """Structured validation error with machine code and actionable Chinese message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class CustomColumnNotFoundError(LookupError):
    """Raised when a custom column does not exist under the caller's `user_id`."""

    def __init__(self, message: str = "未找到对应的自定义指标列。") -> None:
        super().__init__(message)
        self.code = "column_not_found"
        self.message = message


class CustomColumnTimeoutError(TimeoutError):
    """Raised when evaluating custom columns exceeds the 2.0-second hard budget."""

    def __init__(self, message: str = "自定义指标列计算超过 2.0 秒超时上限。") -> None:
        super().__init__(message)
        self.code = "evaluation_timeout"
        self.message = message


# ---------------------------------------------------------------------------
# Closed Pydantic strict-mode AST (§6.4 #1)
# ---------------------------------------------------------------------------
class SeriesOpNode(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["series_op"]
    op: Literal[
        "rolling_corr",
        "rolling_beta",
        "relative_return",
        "relative_rsi",
        "sma_deviation",
        "ema_deviation",
        "drawdown_from_high",
        "rebound_from_low",
        "realized_volatility",
        "volume_ratio",
    ]
    window_days: int
    benchmark: str | None = None

    @field_validator("window_days", mode="before")
    @classmethod
    def _validate_raw_window_days(cls, v: Any) -> int:
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError(
                f"window_days 必须为 {MIN_WINDOW_DAYS}..{MAX_WINDOW_DAYS} 之间的整数，不能为字符串或布尔值。"
            )
        if not (MIN_WINDOW_DAYS <= v <= MAX_WINDOW_DAYS):
            raise ValueError(
                f"window_days 必须在 {MIN_WINDOW_DAYS}..{MAX_WINDOW_DAYS} 之间，当前为 {v}。"
            )
        return v

    @model_validator(mode="after")
    def _validate_series_op(self) -> SeriesOpNode:
        if not (MIN_WINDOW_DAYS <= self.window_days <= MAX_WINDOW_DAYS):
            raise ValueError(
                f"window_days 必须在 {MIN_WINDOW_DAYS}..{MAX_WINDOW_DAYS} 之间，当前为 {self.window_days}。"
            )
        if self.op in BENCHMARK_SERIES_OPS:
            raw_b = (self.benchmark or "").strip().upper()
            if not raw_b:
                raise ValueError(
                    f"算子 `{self.op}` 必须指定外部基准标的 `benchmark`（例如 `\"TLT\"` 或 `\"SPY\"`）。"
                )
            if not _BENCHMARK_RE.match(raw_b):
                raise ValueError(
                    f"基准标的 `{self.benchmark}` 格式不合法，仅允许大写字母、数字及 `.` `_` `-` `^`（长度 1..20）。"
                )
            self.benchmark = raw_b
        else:
            if self.benchmark is not None:
                raise ValueError(
                    f"算子 `{self.op}` 不接受外部基准参数 `benchmark`，请省略该字段或设为 null。"
                )
        return self


class ColRefNode(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["col_ref"]
    ref: str

    @model_validator(mode="after")
    def _validate_col_ref(self) -> ColRefNode:
        cleaned = self.ref.strip()
        if not cleaned:
            raise ValueError("col_ref 的 `ref` 不能为空。")
        if cleaned in BUILTIN_NUMERIC_COLUMNS:
            self.ref = cleaned
            return self
        if cleaned.startswith(CUSTOM_REF_PREFIX):
            slug = cleaned[len(CUSTOM_REF_PREFIX) :]
            if ":" in slug or "/" in slug:
                raise ValueError(
                    f"不允许跨用户或带路径前缀的列引用 `{cleaned}`，自定义列引用格式必须为 `custom:<slug>`。"
                )
            if not _SLUG_RE.match(slug):
                raise ValueError(
                    f"自定义列引用 `{cleaned}` 中的标识 `{slug}` 不合法，须以小写字母开头，仅含小写字母、数字与下划线。"
                )
            self.ref = f"{CUSTOM_REF_PREFIX}{slug}"
            return self
        raise ValueError(
            f"不允许引用列 `{cleaned}`。仅支持内置数值列（{', '.join(sorted(BUILTIN_NUMERIC_COLUMNS))}）"
            "或本人已创建的自定义列 `custom:<slug>`。"
        )


class ConstNode(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["const"]
    value: float | int

    @field_validator("value", mode="before")
    @classmethod
    def _validate_raw_const_value(cls, v: Any) -> float:
        if isinstance(v, bool):
            raise ValueError("const 节点的 `value` 必须为有限数字，不能为布尔值。")
        if isinstance(v, int):
            # Check integer range BEFORE converting to float so huge integers (e.g. 10**400)
            # never raise OverflowError outside Pydantic validation.
            if abs(v) > CONST_INT_ABS_LIMIT:
                raise ValueError(
                    f"const 节点的 `value` 超出允许范围 [{-CONST_ABS_LIMIT:g}, {CONST_ABS_LIMIT:g}]。"
                )
            return float(v)
        if isinstance(v, float):
            if not math.isfinite(v):
                raise ValueError("const 节点的 `value` 必须为有限浮点数（不能为 NaN 或无穷大）。")
            if abs(v) > CONST_ABS_LIMIT:
                raise ValueError(
                    f"const 节点的 `value` 超出允许范围 [{-CONST_ABS_LIMIT:g}, {CONST_ABS_LIMIT:g}]。"
                )
            return v
        raise ValueError("const 节点的 `value` 必须为有限数字（整数或浮点数）。")

    @model_validator(mode="after")
    def _validate_const(self) -> ConstNode:
        if isinstance(self.value, int) and abs(self.value) > CONST_INT_ABS_LIMIT:
            raise ValueError(
                f"const 节点的 `value` 超出允许范围 [{-CONST_ABS_LIMIT:g}, {CONST_ABS_LIMIT:g}]。"
            )
        num = float(self.value)
        if not math.isfinite(num):
            raise ValueError("const 节点的 `value` 必须为有限浮点数（不能为 NaN 或无穷大）。")
        if abs(num) > CONST_ABS_LIMIT:
            raise ValueError(
                f"const 节点的 `value` 超出允许范围 [{-CONST_ABS_LIMIT:g}, {CONST_ABS_LIMIT:g}]。"
            )
        self.value = num
        return self


class BinaryOpNode(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["binary_op"]
    op: Literal["add", "sub", "mul", "div"]
    left: ExprNode
    right: ExprNode


ExprNode = Annotated[
    Union[SeriesOpNode, ColRefNode, ConstNode, BinaryOpNode],
    Field(discriminator="kind"),
]

BinaryOpNode.model_rebuild()
_EXPR_NODE_ADAPTER: TypeAdapter[ExprNode] = TypeAdapter(ExprNode)


# ---------------------------------------------------------------------------
# Metadata validators
# ---------------------------------------------------------------------------
def validate_slug(raw_slug: Any) -> str:
    if not isinstance(raw_slug, str):
        raise CustomColumnValidationError("invalid_slug", "自定义列标识 `slug` 必须为字符串。")
    slug = raw_slug.strip()
    if not _SLUG_RE.match(slug):
        raise CustomColumnValidationError(
            "invalid_slug",
            f"自定义列标识 `{slug}` 不合法：须以小写字母开头，仅含小写字母、数字和下划线，长度 1..64。",
        )
    return slug


def validate_label(raw_label: Any) -> str:
    if not isinstance(raw_label, str):
        raise CustomColumnValidationError("invalid_label", "自定义列显示名称 `label` 必须为字符串。")
    label = raw_label.strip()
    if not label or len(label) > 64:
        raise CustomColumnValidationError(
            "invalid_label",
            "自定义列显示名称 `label` 长度须在 1..64 个字符之间。",
        )
    return label


def validate_format_type(raw_format: Any) -> str:
    if not isinstance(raw_format, str):
        raise CustomColumnValidationError(
            "invalid_format_type",
            f"format_type 必须为以下值之一：{', '.join(sorted(ALLOWED_FORMAT_TYPES))}。",
        )
    fmt = raw_format.strip().lower()
    if fmt not in ALLOWED_FORMAT_TYPES:
        raise CustomColumnValidationError(
            "invalid_format_type",
            f"不支持的 format_type `{raw_format}`，可选值：{', '.join(sorted(ALLOWED_FORMAT_TYPES))}。",
        )
    return fmt


def validate_decimals(raw_decimals: Any) -> int:
    if isinstance(raw_decimals, bool) or not isinstance(raw_decimals, int):
        raise CustomColumnValidationError("invalid_decimals", "decimals 必须为 0..4 之间的整数。")
    if not (0 <= raw_decimals <= 4):
        raise CustomColumnValidationError(
            "invalid_decimals",
            f"decimals 必须在 0..4 之间，当前为 {raw_decimals}。",
        )
    return raw_decimals


def validate_description(raw_desc: Any) -> str | None:
    if raw_desc is None:
        return None
    if not isinstance(raw_desc, str):
        raise CustomColumnValidationError("invalid_description", "description 必须为字符串或 null。")
    text = raw_desc.strip()
    if len(text) > 500:
        raise CustomColumnValidationError("invalid_description", "description 长度不能超过 500 个字符。")
    return text or None


# ---------------------------------------------------------------------------
# Parsed AST metadata & cache key construction (§6.4 #3)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ParsedFormulaSpec:
    ast: ExprNode
    canonical_spec: dict[str, Any]
    spec_hash: str
    node_count: int
    depth: int
    benchmarks: tuple[str, ...]
    max_window_days: int
    builtin_refs: tuple[str, ...]
    custom_refs: tuple[str, ...]
    is_pure_market_spec: bool


_MAX_RAW_NODE_KEYS = 16


def _precheck_raw_ast_structure(
    raw: Any,
    *,
    max_nodes: int = MAX_AST_NODES,
    max_depth: int = MAX_AST_DEPTH,
) -> None:
    """Iterative pre-scan on raw dicts: stops immediately at the 16th node or 5th level.

    Runs BEFORE Pydantic constructs any AST object and BEFORE any database connection
    is acquired, bounding both wide and deep adversarial trees in O(MAX_AST_NODES) time.
    """
    if not isinstance(raw, Mapping):
        raise CustomColumnValidationError(
            "invalid_spec",
            "formula_spec 必须为 JSON 对象（包含 kind 字段的表达式节点）。",
        )
    stack: list[tuple[Mapping[str, Any], int]] = [(raw, 1)]
    node_count = 0
    while stack:
        node, depth = stack.pop()
        if depth > max_depth:
            raise CustomColumnValidationError(
                "ast_too_deep",
                f"表达式树嵌套深度超过上限 {MAX_AST_DEPTH} 层。",
            )
        node_count += 1
        if node_count > max_nodes:
            raise CustomColumnValidationError(
                "ast_too_many_nodes",
                f"表达式节点总数超过上限 {MAX_AST_NODES} 个。",
            )
        if len(node) > _MAX_RAW_NODE_KEYS:
            raise CustomColumnValidationError(
                "invalid_spec",
                "formula_spec 节点包含过多字段，仅允许封闭表达式节点字段。",
            )
        # Push right before left so traversal visits left-to-right deterministically
        for child_key in ("right", "left"):
            if child_key in node and node[child_key] is not None:
                child = node[child_key]
                if isinstance(child, Mapping):
                    stack.append((child, depth + 1))
                elif depth + 1 > max_depth:
                    raise CustomColumnValidationError(
                        "ast_too_deep",
                        f"表达式树嵌套深度超过上限 {MAX_AST_DEPTH} 层。",
                    )


def _translate_pydantic_msg_zh(err_type: str, loc: str, msg: str) -> str:
    """Translate standard Pydantic v2 error messages into actionable Chinese explanations."""
    clean = msg.removeprefix("Value error, ")
    # Already Chinese from custom validators
    if any("\u4e00" <= ch <= "\u9fff" for ch in clean):
        return clean
    field_label = f"字段 `{loc}`" if loc else "参数"
    if err_type == "missing":
        return f"缺少必填{field_label}。"
    if err_type in ("int_type", "int_parsing", "int_from_float"):
        return f"{field_label}必须为整数。"
    if err_type in ("float_type", "float_parsing"):
        return f"{field_label}必须为数字。"
    if err_type == "string_type":
        return f"{field_label}必须为字符串。"
    if err_type == "dict_type":
        return f"{field_label}必须为字典（JSON 对象）。"
    if err_type == "list_type":
        return f"{field_label}必须为数组（列表）。"
    if err_type == "bool_type":
        return f"{field_label}必须为布尔值（true 或 false）。"
    if err_type == "union_tag_not_found":
        return f"{field_label}缺少节点类型字段 `kind`（允许值：series_op / col_ref / const / binary_op）。"
    if err_type == "union_tag_invalid":
        return f"{field_label}的节点类型 `kind` 不合法，仅支持 series_op / col_ref / const / binary_op。"
    if err_type == "literal_error":
        return f"{field_label}取值不在允许范围内：{clean}"
    return f"{field_label}校验失败：{clean}"


def _format_pydantic_error(exc: ValidationError) -> CustomColumnValidationError:
    errors = exc.errors()
    if not errors:
        return CustomColumnValidationError("invalid_spec", "formula_spec 校验失败。")
    first = errors[0]
    err_type = str(first.get("type") or "")
    loc_parts = [str(p) for p in (first.get("loc") or ())]
    loc = ".".join(loc_parts)
    msg = str(first.get("msg") or "格式不合法")
    if err_type == "extra_forbidden":
        return CustomColumnValidationError(
            "invalid_spec",
            f"formula_spec 包含未允许的未知字段 `{loc}`（仅允许封闭节点字段）。",
        )
    if "window_days" in loc_parts or "window_days" in msg:
        return CustomColumnValidationError(
            "invalid_window_days",
            _translate_pydantic_msg_zh(err_type, loc, msg),
        )
    if "benchmark" in loc_parts or "benchmark" in msg:
        return CustomColumnValidationError(
            "invalid_benchmark",
            _translate_pydantic_msg_zh(err_type, loc, msg),
        )
    if "跨用户" in msg:
        return CustomColumnValidationError(
            "cross_user_or_unknown_col_ref", msg.removeprefix("Value error, ")
        )
    if "ref" in loc_parts or "col_ref" in msg:
        return CustomColumnValidationError(
            "invalid_col_ref",
            _translate_pydantic_msg_zh(err_type, loc, msg),
        )
    detail = _translate_pydantic_msg_zh(err_type, loc, msg)
    return CustomColumnValidationError("invalid_spec", detail)


def _walk_ast(
    node: ExprNode,
) -> tuple[int, int, set[str], int, set[str], set[str]]:
    """Return (node_count, depth, benchmarks, max_window_days, builtin_refs, custom_refs)."""
    if isinstance(node, SeriesOpNode):
        benchmarks = {node.benchmark} if node.benchmark else set()
        return 1, 1, benchmarks, node.window_days, set(), set()
    if isinstance(node, ColRefNode):
        if node.ref.startswith(CUSTOM_REF_PREFIX):
            return 1, 1, set(), 0, set(), {node.ref[len(CUSTOM_REF_PREFIX) :]}
        return 1, 1, set(), 0, {node.ref}, set()
    if isinstance(node, ConstNode):
        return 1, 1, set(), 0, set(), set()
    if isinstance(node, BinaryOpNode):
        lc, ld, lb, lw, lbi, lcu = _walk_ast(node.left)
        rc, rd, rb, rw, rbi, rcu = _walk_ast(node.right)
        return (
            1 + lc + rc,
            1 + max(ld, rd),
            lb | rb,
            max(lw, rw),
            lbi | rbi,
            lcu | rcu,
        )
    raise CustomColumnValidationError("invalid_spec", "未知表达式节点类型。")


def _extract_custom_refs_from_raw(raw_spec: Any) -> set[str]:
    """Best-effort extract `custom:<slug>` refs from an already-stored spec dict."""
    refs: set[str] = set()
    stack: list[Any] = [raw_spec]
    while stack:
        cur = stack.pop()
        if not isinstance(cur, Mapping):
            continue
        if cur.get("kind") == "col_ref":
            r = str(cur.get("ref") or "").strip()
            if r.startswith(CUSTOM_REF_PREFIX):
                refs.add(r[len(CUSTOM_REF_PREFIX) :])
        if "left" in cur:
            stack.append(cur["left"])
        if "right" in cur:
            stack.append(cur["right"])
    return refs


def detect_dag_and_toposort(
    deps_by_slug: Mapping[str, Sequence[str] | set[str]],
) -> list[str]:
    """Validate DAG acyclicity and return topological evaluation order (dependencies first).

    Raises ``CustomColumnValidationError("circular_reference", ...)`` if any cycle exists.
    """
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=visited
    order: list[str] = []
    path: list[str] = []

    def _dfs(node: str) -> None:
        st = state.get(node, 0)
        if st == 2:
            return
        if st == 1:
            idx = path.index(node) if node in path else 0
            cycle = path[idx:] + [node]
            raise CustomColumnValidationError(
                "circular_reference",
                f"检测到自定义列循环引用：{' -> '.join(cycle)}。",
            )
        state[node] = 1
        path.append(node)
        for dep in sorted(deps_by_slug.get(node, ())):
            if dep in deps_by_slug:
                _dfs(dep)
        path.pop()
        state[node] = 2
        order.append(node)

    for slug in sorted(deps_by_slug.keys()):
        if state.get(slug, 0) == 0:
            _dfs(slug)
    return order


def build_custom_column_cache_key(
    *,
    user_id: str,
    spec_hash: str,
    symbol: str,
    provider: str = "default",
    price_treatment: str = "split_adjusted",
    input_version: str | None = None,
    bar_date: str | None = None,
) -> str:
    """Build strictly per-user in-process cache key (§6.4 #3).

    Custom column values are NEVER shared across users: every key binds
    `(user_id, effective_spec_hash_including_dep_formulas_and_decimals, symbol, provider,
    price_treatment, input_version)`.
    """
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("user_id is required for custom column cache key")
    sym = str(symbol or "").strip().upper()
    prov = str(provider or "default").strip().lower()
    pt = str(price_treatment or "split_adjusted").strip().lower()
    ver = str(input_version if input_version is not None else (bar_date or "none")).strip()
    sh = str(spec_hash or "").strip().lower()
    if not sh or not sym:
        raise ValueError("spec_hash and symbol are required to build custom column cache key")
    return f"dalton:watchlist:custom_col:v2:{uid}:{sh}:{sym}:{prov}:{pt}:{ver}"


# ---------------------------------------------------------------------------
# Parsed bar series & pure Python/NumPy indicator functions (§6.4 #1)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class _ParsedBarSeries:
    dates: tuple[date | None, ...]
    closes: np.ndarray
    highs: np.ndarray
    lows: np.ndarray
    volumes: np.ndarray
    date_to_index: dict[date, int]
    bar_date_iso: str


def preload_symbol_timezones(symbols: Sequence[str]) -> dict[str, ZoneInfo]:
    """Pre-resolve exchange timezones for ``symbols`` outside the interpreter (pure in-memory)."""
    out: dict[str, ZoneInfo] = {}
    for raw_sym in symbols:
        sym = str(raw_sym or "").strip().upper()
        if sym and sym not in out:
            out[sym] = exchange_timezone_for_symbol(sym)
    return out


def _lossless_float_token(value: float) -> str:
    """Lossless IEEE-754 float64 encoding (normalizing ``-0.0`` to ``0.0``) matching ``np.float64``."""
    f = float(value)
    return (0.0 if f == 0.0 else f).hex()


def _bars_history_version(
    bars: Sequence[Mapping[str, Any]],
    *,
    tz: ZoneInfo | None = None,
    symbol: str | None = None,
    deadline: float | None = None,
) -> str | None:
    """Compute a deterministic lossless content fingerprint across the full bounded daily bar history.

    Covers every bar's date, close, high, low, and volume in canonical sorted-date order
    (matching ``_parse_bar_series``) using full float64 precision. Returns ``None`` when the
    series is empty or any valid bar lacks a reliable date, signalling callers to bypass the
    cache rather than key on incomplete input versions.
    """
    if deadline is not None and time.monotonic() > deadline:
        raise CustomColumnTimeoutError()
    if not bars:
        return None
    eff_tz = tz if tz is not None else exchange_timezone_for_symbol(symbol)
    bounded = bars[-MAX_BARS_PER_SERIES:] if len(bars) > MAX_BARS_PER_SERIES else bars
    by_dt: dict[date, tuple[float, float, float, float | None]] = {}
    for idx, bar in enumerate(bounded):
        if deadline is not None and (idx & 0xFF) == 0 and time.monotonic() > deadline:
            raise CustomColumnTimeoutError()
        c = _bar_close(bar)
        if c is None or c <= 0:
            continue
        dt = _bar_date(bar, tz=eff_tz)
        if dt is None:
            return None
        h = _bar_high(bar)
        lo = _bar_low(bar)
        v = _bar_volume(bar)
        by_dt[dt] = (
            c,
            h if (h is not None and h > 0) else c,
            lo if (lo is not None and lo > 0) else c,
            v if (v is not None and v >= 0) else None,
        )
    if not by_dt:
        return None
    sorted_dates = sorted(by_dt.keys())
    digest = hashlib.blake2b(digest_size=12)
    for idx, dt in enumerate(sorted_dates):
        if deadline is not None and (idx & 0xFF) == 0 and time.monotonic() > deadline:
            raise CustomColumnTimeoutError()
        c, h_eff, lo_eff, v_eff = by_dt[dt]
        v_str = _lossless_float_token(v_eff) if v_eff is not None else ""
        digest.update(
            f"{dt.isoformat()}|{_lossless_float_token(c)}|{_lossless_float_token(h_eff)}|{_lossless_float_token(lo_eff)}|{v_str};".encode(
                "ascii"
            )
        )
    return f"{sorted_dates[-1].isoformat()}:{len(sorted_dates)}:{digest.hexdigest()}"


def _quote_input_version(metrics: Mapping[str, Any]) -> str:
    """Build deterministic lossless quote fingerprint for intraday price/high/low overrides."""
    lp = _to_float(metrics.get("price"))
    dh = _to_float(metrics.get("day_high"))
    dl = _to_float(metrics.get("day_low"))
    parts: list[str] = []
    if lp is not None and lp > 0:
        parts.append(f"p={_lossless_float_token(lp)}")
    if dh is not None and dh > 0:
        parts.append(f"h={_lossless_float_token(dh)}")
    if dl is not None and dl > 0:
        parts.append(f"l={_lossless_float_token(dl)}")
    return ",".join(parts) if parts else "eod"


def _parse_bar_series(
    bars: Sequence[Mapping[str, Any]],
    *,
    symbol: str | None = None,
    tz: ZoneInfo | None = None,
    latest_price: float | None = None,
    day_high: float | None = None,
    day_low: float | None = None,
    deadline: float | None = None,
) -> _ParsedBarSeries:
    if deadline is not None and time.monotonic() > deadline:
        raise CustomColumnTimeoutError()
    eff_tz = tz if tz is not None else exchange_timezone_for_symbol(symbol)
    bounded_bars = bars[-MAX_BARS_PER_SERIES:] if bars and len(bars) > MAX_BARS_PER_SERIES else (bars or ())
    raw_rows: list[tuple[date | None, float, float, float, float]] = []
    for idx, bar in enumerate(bounded_bars):
        if deadline is not None and (idx & 0xFF) == 0 and time.monotonic() > deadline:
            raise CustomColumnTimeoutError()
        c = _bar_close(bar)
        if c is None or c <= 0:
            continue
        dt = _bar_date(bar, tz=eff_tz)
        h = _bar_high(bar)
        lo = _bar_low(bar)
        v = _bar_volume(bar)
        raw_rows.append(
            (
                dt,
                c,
                h if (h is not None and h > 0) else c,
                lo if (lo is not None and lo > 0) else c,
                v if (v is not None and v >= 0) else math.nan,
            )
        )
    if deadline is not None and time.monotonic() > deadline:
        raise CustomColumnTimeoutError()

    if raw_rows and all(r[0] is not None for r in raw_rows):
        by_dt: dict[date, tuple[date | None, float, float, float, float]] = {}
        for r in raw_rows:
            assert r[0] is not None
            by_dt[r[0]] = r
        parsed = [by_dt[d] for d in sorted(by_dt.keys())]
    else:
        parsed = raw_rows

    if not parsed:
        empty = np.empty(0, dtype=np.float64)
        return _ParsedBarSeries(
            dates=(),
            closes=empty,
            highs=empty,
            lows=empty,
            volumes=empty,
            date_to_index={},
            bar_date_iso="none",
        )

    dates = tuple(r[0] for r in parsed)
    closes = np.array([r[1] for r in parsed], dtype=np.float64)
    highs = np.array([r[2] for r in parsed], dtype=np.float64)
    lows = np.array([r[3] for r in parsed], dtype=np.float64)
    volumes = np.array([r[4] for r in parsed], dtype=np.float64)

    lp = _to_float(latest_price)
    if lp is not None and lp > 0:
        closes[-1] = lp
    dh = _to_float(day_high)
    if dh is not None and dh > highs[-1]:
        highs[-1] = dh
    dl = _to_float(day_low)
    if dl is not None and dl > 0 and dl < lows[-1]:
        lows[-1] = dl

    d2i: dict[date, int] = {}
    for idx, d in enumerate(dates):
        if d is not None:
            d2i[d] = idx

    last_dt = dates[-1]
    bar_date_iso = last_dt.isoformat() if last_dt is not None else f"len{len(parsed)}"
    return _ParsedBarSeries(
        dates=dates,
        closes=closes,
        highs=highs,
        lows=lows,
        volumes=volumes,
        date_to_index=d2i,
        bar_date_iso=bar_date_iso,
    )


def _align_closes(
    sym_series: _ParsedBarSeries,
    bench_series: _ParsedBarSeries | None,
) -> tuple[np.ndarray, np.ndarray]:
    """Align symbol and benchmark positive close series by common trade date."""
    if bench_series is None or len(sym_series.closes) == 0 or len(bench_series.closes) == 0:
        empty = np.empty(0, dtype=np.float64)
        return empty, empty

    if sym_series.date_to_index and bench_series.date_to_index:
        common_dates = sorted(
            set(sym_series.date_to_index.keys()) & set(bench_series.date_to_index.keys())
        )
        if not common_dates:
            empty = np.empty(0, dtype=np.float64)
            return empty, empty
        s_idx = [sym_series.date_to_index[d] for d in common_dates]
        b_idx = [bench_series.date_to_index[d] for d in common_dates]
        return sym_series.closes[s_idx], bench_series.closes[b_idx]

    # Fallback when synthetic bars have no dates: align tails by length
    n = min(len(sym_series.closes), len(bench_series.closes))
    return sym_series.closes[-n:], bench_series.closes[-n:]


def _finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _op_rolling_corr(
    sym_series: _ParsedBarSeries,
    window_days: int,
    bench_series: _ParsedBarSeries | None,
) -> float | None:
    sc, bc = _align_closes(sym_series, bench_series)
    if len(sc) < window_days + 1:
        return None
    sc_w = sc[-(window_days + 1) :]
    bc_w = bc[-(window_days + 1) :]
    if np.any(sc_w <= 0) or np.any(bc_w <= 0):
        return None
    rs = np.diff(sc_w) / sc_w[:-1]
    rb = np.diff(bc_w) / bc_w[:-1]
    rs_c = rs - np.mean(rs)
    rb_c = rb - np.mean(rb)
    denom = float(np.sqrt(np.sum(rs_c * rs_c) * np.sum(rb_c * rb_c)))
    if denom < DIV_ZERO_EPSILON or not math.isfinite(denom):
        return None
    corr = float(np.sum(rs_c * rb_c)) / denom
    if not math.isfinite(corr):
        return None
    return max(-1.0, min(1.0, corr))


def _op_rolling_beta(
    sym_series: _ParsedBarSeries,
    window_days: int,
    bench_series: _ParsedBarSeries | None,
) -> float | None:
    sc, bc = _align_closes(sym_series, bench_series)
    if len(sc) < window_days + 1:
        return None
    sc_w = sc[-(window_days + 1) :]
    bc_w = bc[-(window_days + 1) :]
    if np.any(sc_w <= 0) or np.any(bc_w <= 0):
        return None
    rs = np.diff(sc_w) / sc_w[:-1]
    rb = np.diff(bc_w) / bc_w[:-1]
    rb_c = rb - np.mean(rb)
    var_b = float(np.sum(rb_c * rb_c))
    if var_b < DIV_ZERO_EPSILON or not math.isfinite(var_b):
        return None
    rs_c = rs - np.mean(rs)
    return _finite_float(float(np.sum(rs_c * rb_c)) / var_b)


def _op_relative_return(
    sym_series: _ParsedBarSeries,
    window_days: int,
    bench_series: _ParsedBarSeries | None,
) -> float | None:
    sc, bc = _align_closes(sym_series, bench_series)
    if len(sc) < window_days + 1:
        return None
    s_base = float(sc[-(window_days + 1)])
    b_base = float(bc[-(window_days + 1)])
    if s_base <= 0 or b_base <= 0:
        return None
    sym_ret = (float(sc[-1]) / s_base) - 1.0
    bench_ret = (float(bc[-1]) / b_base) - 1.0
    return _finite_float((sym_ret - bench_ret) * 100.0)


def _op_relative_rsi(
    sym_series: _ParsedBarSeries,
    window_days: int,
    bench_series: _ParsedBarSeries | None,
) -> float | None:
    """Wilder RSI of the aligned relative-strength ratio series ``symbol_close / benchmark_close``."""
    sc, bc = _align_closes(sym_series, bench_series)
    if len(sc) < window_days + 1:
        return None
    if np.any(bc <= 0):
        return None
    ratio = sc / bc
    return _finite_float(wilder_rsi(ratio.tolist(), window_days))


def _op_sma_deviation(
    sym_series: _ParsedBarSeries,
    window_days: int,
    _bench_series: _ParsedBarSeries | None,
) -> float | None:
    closes = sym_series.closes
    if len(closes) < window_days:
        return None
    sma = float(np.mean(closes[-window_days:]))
    if sma < DIV_ZERO_EPSILON or not math.isfinite(sma):
        return None
    return _finite_float(((float(closes[-1]) / sma) - 1.0) * 100.0)


def _op_ema_deviation(
    sym_series: _ParsedBarSeries,
    window_days: int,
    _bench_series: _ParsedBarSeries | None,
) -> float | None:
    closes = sym_series.closes
    if len(closes) < window_days:
        return None
    alpha = 2.0 / (window_days + 1.0)
    ema = float(np.mean(closes[:window_days]))
    for val in closes[window_days:]:
        ema = alpha * float(val) + (1.0 - alpha) * ema
    if ema < DIV_ZERO_EPSILON or not math.isfinite(ema):
        return None
    return _finite_float(((float(closes[-1]) / ema) - 1.0) * 100.0)


def _op_drawdown_from_high(
    sym_series: _ParsedBarSeries,
    window_days: int,
    _bench_series: _ParsedBarSeries | None,
) -> float | None:
    if len(sym_series.closes) < 2:
        return None
    window_highs = sym_series.highs[-window_days:]
    peak = float(np.max(window_highs))
    if peak < DIV_ZERO_EPSILON or not math.isfinite(peak):
        return None
    current = float(sym_series.closes[-1])
    return _finite_float(((current / peak) - 1.0) * 100.0)


def _op_rebound_from_low(
    sym_series: _ParsedBarSeries,
    window_days: int,
    _bench_series: _ParsedBarSeries | None,
) -> float | None:
    if len(sym_series.closes) < 2:
        return None
    window_lows = sym_series.lows[-window_days:]
    trough = float(np.min(window_lows))
    if trough < DIV_ZERO_EPSILON or not math.isfinite(trough):
        return None
    current = float(sym_series.closes[-1])
    return _finite_float(((current / trough) - 1.0) * 100.0)


def _op_realized_volatility(
    sym_series: _ParsedBarSeries,
    window_days: int,
    _bench_series: _ParsedBarSeries | None,
) -> float | None:
    closes = sym_series.closes
    if len(closes) < window_days + 1:
        return None
    tail = closes[-(window_days + 1) :]
    if np.any(tail <= 0):
        return None
    log_rets = np.diff(np.log(tail))
    std = float(np.std(log_rets, ddof=1))
    return _finite_float(std * math.sqrt(252.0) * 100.0)


def _op_volume_ratio(
    sym_series: _ParsedBarSeries,
    window_days: int,
    _bench_series: _ParsedBarSeries | None,
) -> float | None:
    vols = sym_series.volumes
    valid = vols[np.isfinite(vols) & (vols >= 0)]
    if len(valid) < window_days:
        return None
    short_w = max(1, min(5, window_days // 4))
    long_avg = float(np.mean(valid[-window_days:]))
    if long_avg < DIV_ZERO_EPSILON or not math.isfinite(long_avg):
        return None
    short_avg = float(np.mean(valid[-short_w:]))
    return _finite_float(short_avg / long_avg)


# Fixed pure-function dispatch tables (zero reflection / eval / dynamic import)
_SERIES_OP_TABLE: dict[
    str,
    Callable[[_ParsedBarSeries, int, _ParsedBarSeries | None], float | None],
] = {
    "rolling_corr": _op_rolling_corr,
    "rolling_beta": _op_rolling_beta,
    "relative_return": _op_relative_return,
    "relative_rsi": _op_relative_rsi,
    "sma_deviation": _op_sma_deviation,
    "ema_deviation": _op_ema_deviation,
    "drawdown_from_high": _op_drawdown_from_high,
    "rebound_from_low": _op_rebound_from_low,
    "realized_volatility": _op_realized_volatility,
    "volume_ratio": _op_volume_ratio,
}


def _bin_add(a: float, b: float) -> float | None:
    return _finite_float(a + b)


def _bin_sub(a: float, b: float) -> float | None:
    return _finite_float(a - b)


def _bin_mul(a: float, b: float) -> float | None:
    return _finite_float(a * b)


def _bin_div(a: float, b: float) -> float | None:
    if not math.isfinite(b) or abs(b) < DIV_ZERO_EPSILON:
        return None
    return _finite_float(a / b)


_BINARY_OP_TABLE: dict[str, Callable[[float, float], float | None]] = {
    "add": _bin_add,
    "sub": _bin_sub,
    "mul": _bin_mul,
    "div": _bin_div,
}


# ---------------------------------------------------------------------------
# CustomColumnEngine
# ---------------------------------------------------------------------------
class CustomColumnEngine:
    """Strict AST validator, DAG checker, and pure-function evaluator for custom columns (§6.4)."""

    @staticmethod
    def validate_dag_and_ownership(
        parsed: ParsedFormulaSpec,
        *,
        user_id: str,
        existing_columns: Sequence[Mapping[str, Any]],
        self_slug: str | None = None,
    ) -> None:
        """Verify strict ownership (every column owned by ``user_id``) and acyclic DAG."""
        uid = str(user_id or "").strip()
        if not uid:
            raise CustomColumnValidationError(
                "invalid_user",
                "校验自定义列依赖时必须提供当前用户 user_id。",
            )
        by_slug: dict[str, Mapping[str, Any]] = {}
        for col in existing_columns:
            col_uid = str(col.get("user_id") or "").strip()
            if not col_uid or col_uid != uid:
                raise CustomColumnValidationError(
                    "cross_user_or_unknown_col_ref",
                    "不允许访问或引用缺少所有者或属于其他用户的自定义指标列。",
                )
            c_slug = str(col.get("slug") or "").strip()
            if c_slug:
                by_slug[c_slug] = col

        if self_slug and self_slug in parsed.custom_refs:
            raise CustomColumnValidationError(
                "circular_reference",
                f"自定义列 `{self_slug}` 不能引用自身。",
            )
        for dep_slug in sorted(parsed.custom_refs):
            if dep_slug not in by_slug:
                raise CustomColumnValidationError(
                    "cross_user_or_unknown_col_ref",
                    f"引用的自定义列 `custom:{dep_slug}` 不存在或不属于当前用户。",
                )

        deps_graph: dict[str, set[str]] = {
            s: _extract_custom_refs_from_raw(c.get("formula_spec"))
            for s, c in by_slug.items()
        }
        target_key = self_slug or "__candidate__"
        deps_graph[target_key] = set(parsed.custom_refs)
        detect_dag_and_toposort(deps_graph)

    @staticmethod
    def validate_spec(
        raw_spec: Any,
        *,
        user_id: str | None = None,
        existing_columns: Sequence[Mapping[str, Any]] | None = None,
        self_slug: str | None = None,
    ) -> ParsedFormulaSpec:
        """Strictly validate ``raw_spec`` against closed JSON AST, resource limits, and per-user DAG."""
        _precheck_raw_ast_structure(raw_spec, max_nodes=MAX_AST_NODES, max_depth=MAX_AST_DEPTH)
        try:
            ast = _EXPR_NODE_ADAPTER.validate_python(raw_spec)
        except ValidationError as exc:
            raise _format_pydantic_error(exc) from exc

        node_count, depth, benchmarks, max_window_days, builtin_refs, custom_refs = _walk_ast(ast)

        if node_count > MAX_AST_NODES:
            raise CustomColumnValidationError(
                "ast_too_many_nodes",
                f"表达式节点总数为 {node_count}，超过上限 {MAX_AST_NODES} 个。",
            )
        if depth > MAX_AST_DEPTH:
            raise CustomColumnValidationError(
                "ast_too_deep",
                f"表达式嵌套深度为 {depth}，超过上限 {MAX_AST_DEPTH} 层。",
            )
        if len(benchmarks) > MAX_BENCHMARKS_PER_FORMULA:
            raise CustomColumnValidationError(
                "too_many_benchmarks",
                f"单公式引用的外部基准标的数为 {len(benchmarks)}（{', '.join(sorted(benchmarks))}），"
                f"超过上限 {MAX_BENCHMARKS_PER_FORMULA} 个。",
            )

        canonical_spec = ast.model_dump(mode="json")
        canonical_json = json.dumps(
            canonical_spec,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        spec_hash = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
        is_pure = (not custom_refs) and all(
            ref in PURE_MARKET_BUILTIN_COLUMNS for ref in builtin_refs
        )

        parsed = ParsedFormulaSpec(
            ast=ast,
            canonical_spec=canonical_spec,
            spec_hash=spec_hash,
            node_count=node_count,
            depth=depth,
            benchmarks=tuple(sorted(benchmarks)),
            max_window_days=max_window_days,
            builtin_refs=tuple(sorted(builtin_refs)),
            custom_refs=tuple(sorted(custom_refs)),
            is_pure_market_spec=is_pure,
        )

        if existing_columns is not None:
            CustomColumnEngine.validate_dag_and_ownership(
                parsed,
                user_id=str(user_id or ""),
                existing_columns=existing_columns,
                self_slug=self_slug,
            )
        elif self_slug and self_slug in custom_refs:
            raise CustomColumnValidationError(
                "circular_reference",
                f"自定义列 `{self_slug}` 不能引用自身。",
            )

        return parsed

    @classmethod
    def _eval_node(
        cls,
        node: ExprNode,
        *,
        sym_series: _ParsedBarSeries,
        benchmark_series: Mapping[str, _ParsedBarSeries],
        builtin_values: Mapping[str, Any],
        custom_values: Mapping[str, float | None],
        deadline: float,
    ) -> float | None:
        if time.monotonic() > deadline:
            raise CustomColumnTimeoutError()

        if isinstance(node, ConstNode):
            return float(node.value)

        if isinstance(node, ColRefNode):
            if node.ref.startswith(CUSTOM_REF_PREFIX):
                slug = node.ref[len(CUSTOM_REF_PREFIX) :]
                return _finite_float(custom_values.get(slug))
            return _finite_float(builtin_values.get(node.ref))

        if isinstance(node, SeriesOpNode):
            if time.monotonic() > deadline:
                raise CustomColumnTimeoutError()
            fn = _SERIES_OP_TABLE[node.op]
            b_series = benchmark_series.get(node.benchmark) if node.benchmark else None
            out = fn(sym_series, node.window_days, b_series)
            if time.monotonic() > deadline:
                raise CustomColumnTimeoutError()
            return out

        if isinstance(node, BinaryOpNode):
            left_val = cls._eval_node(
                node.left,
                sym_series=sym_series,
                benchmark_series=benchmark_series,
                builtin_values=builtin_values,
                custom_values=custom_values,
                deadline=deadline,
            )
            if time.monotonic() > deadline:
                raise CustomColumnTimeoutError()
            if left_val is None:
                return None
            right_val = cls._eval_node(
                node.right,
                sym_series=sym_series,
                benchmark_series=benchmark_series,
                builtin_values=builtin_values,
                custom_values=custom_values,
                deadline=deadline,
            )
            if time.monotonic() > deadline:
                raise CustomColumnTimeoutError()
            if right_val is None:
                return None
            out = _BINARY_OP_TABLE[node.op](left_val, right_val)
            if time.monotonic() > deadline:
                raise CustomColumnTimeoutError()
            return out

        return None

    @classmethod
    def evaluate_columns(
        cls,
        *,
        user_id: str,
        columns: Sequence[Mapping[str, Any]],
        symbols: Sequence[str],
        bars_by_symbol: Mapping[str, Sequence[Mapping[str, Any]]],
        metrics_by_symbol: Mapping[str, Mapping[str, Any]] | None = None,
        benchmark_bars: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        long_bars_by_symbol: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        long_benchmark_bars: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        tz_by_symbol: Mapping[str, ZoneInfo] | None = None,
        provider_name: str = "default",
        price_treatment: str = "split_adjusted",
        timeout_seconds: float = MAX_EVAL_TIMEOUT_SECONDS,
        deadline: float | None = None,
        use_cache: bool = True,
        preloaded_cache: Mapping[str, float] | None = None,
        _publish_gate: _PublishDecisionGate | None = None,
    ) -> dict[str, dict[str, float | None]]:
        """Evaluate a user's custom columns across ``symbols`` in DAG topological order.

        Returns ``{symbol: {slug: rounded_float_or_None}}``.
        - Strict ownership: every column MUST have ``user_id == current user_id``.
        - Dependent custom columns receive unrounded upstream float values; display
          ``decimals`` rounding is applied strictly at output time.
        - Formulas referencing live-price or valuation built-ins bypass cache and
          synthesize live in memory.
        - Cache keys propagate transitive market input versions (daily bar history &
          benchmarks) along the dependency DAG; formulas whose market inputs cannot be
          reliably versioned skip the cache.
        - Cache writes are staged and published ONLY after re-checking ``deadline``
          inside ``_CUSTOM_COL_CACHE_LOCK``.
        Raises:
            CustomColumnValidationError: on >500 symbols, invalid AST, cycle, or foreign/unowned column.
            CustomColumnTimeoutError: if wall-clock evaluation exceeds ``timeout_seconds`` (capped at 2.0s)
                or an explicit caller-supplied ``deadline``.
        """
        effective_timeout = min(max(0.001, float(timeout_seconds)), MAX_EVAL_TIMEOUT_SECONDS)
        now_entry = time.monotonic()
        computed_deadline = now_entry + effective_timeout
        eff_deadline = (
            computed_deadline if deadline is None else min(float(deadline), computed_deadline)
        )
        if (_publish_gate is not None and _publish_gate.is_timed_out()) or now_entry > eff_deadline:
            if _publish_gate is not None:
                _publish_gate.try_timeout()
            raise CustomColumnTimeoutError()

        uid = str(user_id or "").strip()
        if not uid:
            raise CustomColumnValidationError("invalid_user", "user_id 不能为空。")

        deduped_symbols = list(
            dict.fromkeys(str(s).strip().upper() for s in symbols if str(s).strip())
        )
        if len(deduped_symbols) > MAX_SYMBOLS_PER_EVAL:
            raise CustomColumnValidationError(
                "too_many_symbols",
                f"单次计算标的数为 {len(deduped_symbols)}，超过上限 {MAX_SYMBOLS_PER_EVAL} 只。",
            )
        if not columns or not deduped_symbols:
            return {sym: {} for sym in deduped_symbols}

        # Validate strict ownership, ASTs, and DAG topological order
        parsed_by_slug: dict[str, ParsedFormulaSpec] = {}
        meta_by_slug: dict[str, Mapping[str, Any]] = {}
        deps_graph: dict[str, set[str]] = {}
        std_benchmarks: set[str] = set()
        long_benchmarks: set[str] = set()

        for col in columns:
            if time.monotonic() > eff_deadline:
                raise CustomColumnTimeoutError()
            col_uid = str(col.get("user_id") or "").strip()
            if not col_uid or col_uid != uid:
                raise CustomColumnValidationError(
                    "cross_user_or_unknown_col_ref",
                    "不允许执行缺少所有者或属于其他用户的自定义指标列。",
                )
            slug = validate_slug(col.get("slug"))
            parsed = cls.validate_spec(
                col.get("formula_spec"),
                user_id=uid,
                existing_columns=columns,
                self_slug=slug,
            )
            parsed_by_slug[slug] = parsed
            meta_by_slug[slug] = col
            deps_graph[slug] = set(parsed.custom_refs)
            if parsed.max_window_days > STANDARD_WINDOW_MAX_DAYS:
                long_benchmarks.update(parsed.benchmarks)
            else:
                std_benchmarks.update(parsed.benchmarks)

        topo_order = detect_dag_and_toposort(deps_graph)

        # Compute transitive effective_spec_hash (including dependent formulas AND decimals),
        # transitive cacheability (live-price / valuation refs are never cached), and
        # transitive market input dependencies (std/long symbol bars + std/long benchmarks).
        effective_hash_by_slug: dict[str, str] = {}
        cacheable_by_slug: dict[str, bool] = {}
        uses_std_bars_by_slug: dict[str, bool] = {}
        uses_long_bars_by_slug: dict[str, bool] = {}
        eff_std_bench_by_slug: dict[str, tuple[str, ...]] = {}
        eff_long_bench_by_slug: dict[str, tuple[str, ...]] = {}
        for slug in topo_order:
            p = parsed_by_slug[slug]
            has_live_or_val = any(
                ref in LIVE_OR_VALUATION_BUILTIN_COLUMNS for ref in p.builtin_refs
            )
            deps_cacheable = all(cacheable_by_slug.get(dep, False) for dep in p.custom_refs)
            cacheable_by_slug[slug] = (not has_live_or_val) and deps_cacheable

            own_long = p.max_window_days > STANDARD_WINDOW_MAX_DAYS
            own_std = 0 < p.max_window_days <= STANDARD_WINDOW_MAX_DAYS
            uses_std_bars_by_slug[slug] = own_std or any(
                uses_std_bars_by_slug.get(dep, False) for dep in p.custom_refs
            )
            uses_long_bars_by_slug[slug] = own_long or any(
                uses_long_bars_by_slug.get(dep, False) for dep in p.custom_refs
            )
            std_b_set = set(p.benchmarks) if (p.benchmarks and not own_long) else set()
            long_b_set = set(p.benchmarks) if (p.benchmarks and own_long) else set()
            for dep in p.custom_refs:
                std_b_set.update(eff_std_bench_by_slug.get(dep, ()))
                long_b_set.update(eff_long_bench_by_slug.get(dep, ()))
            eff_std_bench_by_slug[slug] = tuple(sorted(std_b_set))
            eff_long_bench_by_slug[slug] = tuple(sorted(long_b_set))

            if not p.custom_refs:
                effective_hash_by_slug[slug] = p.spec_hash
            else:
                dep_sig = [
                    (
                        dep,
                        effective_hash_by_slug.get(dep, ""),
                        int(meta_by_slug[dep].get("decimals", 2)),
                    )
                    for dep in sorted(p.custom_refs)
                ]
                combo = json.dumps(
                    {"self": p.spec_hash, "deps": dep_sig},
                    sort_keys=True,
                    separators=(",", ":"),
                )
                effective_hash_by_slug[slug] = hashlib.sha256(combo.encode("utf-8")).hexdigest()

        any_uses_std_bars = any(uses_std_bars_by_slug.values())
        any_uses_long_bars = any(uses_long_bars_by_slug.values())

        tz_map = tz_by_symbol or {}

        def _tz_for(s: str) -> ZoneInfo:
            return tz_map.get(s) or exchange_timezone_for_symbol(s)

        # Prepare standard and long-window benchmark bar lookup tables (full bounded history version; lazy parse)
        all_bench_std = benchmark_bars or {}
        all_bench_long = long_benchmark_bars if long_benchmark_bars is not None else all_bench_std
        long_bars_src = long_bars_by_symbol if long_bars_by_symbol is not None else bars_by_symbol

        def _build_bench_state(
            bench_syms: set[str],
            primary_bench_map: Mapping[str, Sequence[Mapping[str, Any]]],
            fallback_sym_map: Mapping[str, Sequence[Mapping[str, Any]]],
        ) -> tuple[
            dict[str, Sequence[Mapping[str, Any]]],
            dict[str, str | None],
            dict[str, _ParsedBarSeries],
        ]:
            raw_map: dict[str, Sequence[Mapping[str, Any]]] = {}
            tag_map: dict[str, str | None] = {}
            parsed_map: dict[str, _ParsedBarSeries] = {}
            for b_sym in sorted(bench_syms):
                if time.monotonic() > eff_deadline:
                    raise CustomColumnTimeoutError()
                raw_b = primary_bench_map.get(b_sym)
                if raw_b is None:
                    raw_b = fallback_sym_map.get(b_sym)
                if raw_b:
                    raw_map[b_sym] = raw_b
                    tag_map[b_sym] = _bars_history_version(
                        raw_b, tz=_tz_for(b_sym), symbol=b_sym, deadline=eff_deadline
                    )
                else:
                    tag_map[b_sym] = None
            return raw_map, tag_map, parsed_map

        std_bench_raw, std_bench_tags, std_bench_parsed = _build_bench_state(
            std_benchmarks, all_bench_std, bars_by_symbol
        )
        long_bench_raw, long_bench_tags, long_bench_parsed = _build_bench_state(
            long_benchmarks, all_bench_long, long_bars_src
        )

        def _get_bench_series(
            use_long: bool,
            needed_for_col: tuple[str, ...],
        ) -> dict[str, _ParsedBarSeries]:
            raw_m = long_bench_raw if use_long else std_bench_raw
            parsed_m = long_bench_parsed if use_long else std_bench_parsed
            for b_sym in needed_for_col:
                if b_sym not in parsed_m and b_sym in raw_m:
                    parsed_m[b_sym] = _parse_bar_series(
                        raw_m[b_sym],
                        symbol=b_sym,
                        tz=_tz_for(b_sym),
                        deadline=eff_deadline,
                    )
            return parsed_m

        metrics_map = metrics_by_symbol or {}
        now_m = time.monotonic()
        results: dict[str, dict[str, float | None]] = {}
        pending_cache_writes: dict[str, float] = {}

        for sym in deduped_symbols:
            if (_publish_gate is not None and _publish_gate.is_timed_out()) or time.monotonic() > eff_deadline:
                if _publish_gate is not None:
                    _publish_gate.try_timeout()
                raise CustomColumnTimeoutError()

            sym_metrics = metrics_map.get(sym) or {}
            if sym_metrics.get("is_private"):
                results[sym] = {slug: None for slug in topo_order}
                continue

            sym_tz = _tz_for(sym)
            std_raw_bars = bars_by_symbol.get(sym) or ()
            long_raw_bars = long_bars_src.get(sym) or ()
            std_bar_ver: str | None = (
                _bars_history_version(
                    std_raw_bars, tz=sym_tz, symbol=sym, deadline=eff_deadline
                )
                if any_uses_std_bars
                else None
            )
            if any_uses_long_bars:
                long_bar_ver: str | None = (
                    std_bar_ver
                    if (long_raw_bars is std_raw_bars and any_uses_std_bars)
                    else _bars_history_version(
                        long_raw_bars, tz=sym_tz, symbol=sym, deadline=eff_deadline
                    )
                )
            else:
                long_bar_ver = None
            quote_ver = _quote_input_version(sym_metrics)

            sym_std_series: _ParsedBarSeries | None = None
            sym_long_series: _ParsedBarSeries | None = None

            # Keep unrounded values for downstream DAG dependencies; round ONLY for output.
            sym_raw_vals: dict[str, float | None] = {}
            sym_out_vals: dict[str, float | None] = {}

            for slug in topo_order:
                if (_publish_gate is not None and _publish_gate.is_timed_out()) or time.monotonic() > eff_deadline:
                    if _publish_gate is not None:
                        _publish_gate.try_timeout()
                    raise CustomColumnTimeoutError()
                parsed = parsed_by_slug[slug]
                col_meta = meta_by_slug[slug]
                decimals = int(col_meta.get("decimals", 2))
                use_long = parsed.max_window_days > STANDARD_WINDOW_MAX_DAYS

                cache_key: str | None = None
                if use_cache and cacheable_by_slug[slug]:
                    ver_parts: list[str] = []
                    version_reliable = True
                    if uses_std_bars_by_slug[slug]:
                        if std_bar_ver is None:
                            version_reliable = False
                        else:
                            ver_parts.append(f"s={std_bar_ver}")
                    if version_reliable and uses_long_bars_by_slug[slug]:
                        if long_bar_ver is None:
                            version_reliable = False
                        else:
                            ver_parts.append(f"ls={long_bar_ver}")
                    if version_reliable and (
                        uses_std_bars_by_slug[slug] or uses_long_bars_by_slug[slug]
                    ):
                        ver_parts.append(f"q={quote_ver}")
                    if version_reliable and eff_std_bench_by_slug[slug]:
                        std_b_parts: list[str] = []
                        for b in eff_std_bench_by_slug[slug]:
                            bt = std_bench_tags.get(b)
                            if bt is None:
                                version_reliable = False
                                break
                            std_b_parts.append(f"{b}={bt}")
                        if version_reliable:
                            ver_parts.append(f"b={','.join(std_b_parts)}")
                    if version_reliable and eff_long_bench_by_slug[slug]:
                        long_b_parts: list[str] = []
                        for b in eff_long_bench_by_slug[slug]:
                            bt = long_bench_tags.get(b)
                            if bt is None:
                                version_reliable = False
                                break
                            long_b_parts.append(f"{b}={bt}")
                        if version_reliable:
                            ver_parts.append(f"lb={','.join(long_b_parts)}")

                    if version_reliable:
                        input_version = "|".join(ver_parts) if ver_parts else "const"
                        cache_key = build_custom_column_cache_key(
                            user_id=uid,
                            spec_hash=effective_hash_by_slug[slug],
                            symbol=sym,
                            provider=provider_name,
                            price_treatment=price_treatment,
                            input_version=input_version,
                        )
                        if preloaded_cache is not None and cache_key in preloaded_cache:
                            cached_raw = float(preloaded_cache[cache_key])
                            sym_raw_vals[slug] = cached_raw
                            sym_out_vals[slug] = round(cached_raw, decimals)
                            continue
                        mem_hit = _cache_get(cache_key, now_m)
                        if time.monotonic() > eff_deadline:
                            raise CustomColumnTimeoutError()
                        if mem_hit is not None:
                            sym_raw_vals[slug] = mem_hit
                            sym_out_vals[slug] = round(mem_hit, decimals)
                            continue

                if use_long:
                    if sym_long_series is None:
                        if long_raw_bars is std_raw_bars and sym_std_series is not None:
                            sym_long_series = sym_std_series
                        else:
                            sym_long_series = _parse_bar_series(
                                long_raw_bars,
                                symbol=sym,
                                tz=sym_tz,
                                latest_price=sym_metrics.get("price"),
                                day_high=sym_metrics.get("day_high"),
                                day_low=sym_metrics.get("day_low"),
                                deadline=eff_deadline,
                            )
                    active_series = sym_long_series
                else:
                    if sym_std_series is None:
                        sym_std_series = _parse_bar_series(
                            std_raw_bars,
                            symbol=sym,
                            tz=sym_tz,
                            latest_price=sym_metrics.get("price"),
                            day_high=sym_metrics.get("day_high"),
                            day_low=sym_metrics.get("day_low"),
                            deadline=eff_deadline,
                        )
                    active_series = sym_std_series

                val = cls._eval_node(
                    parsed.ast,
                    sym_series=active_series,
                    benchmark_series=(
                        _get_bench_series(use_long, parsed.benchmarks)
                        if parsed.benchmarks
                        else std_bench_parsed
                    ),
                    builtin_values=sym_metrics,
                    custom_values=sym_raw_vals,
                    deadline=eff_deadline,
                )
                if time.monotonic() > eff_deadline:
                    raise CustomColumnTimeoutError()

                if val is not None and math.isfinite(val):
                    sym_raw_vals[slug] = val
                    sym_out_vals[slug] = round(val, decimals)
                    if cache_key is not None:
                        pending_cache_writes[cache_key] = val
                else:
                    sym_raw_vals[slug] = None
                    sym_out_vals[slug] = None

            results[sym] = sym_out_vals

        # Single atomic publish step: timeout check & cache commit share `_publish_gate`
        # with the async waiter so a timeout guarantees zero entries written and a committed
        # publish always returns its result without raising timeout.
        if pending_cache_writes:
            if _publish_gate is not None:
                _cache_put_many(
                    pending_cache_writes,
                    deadline=eff_deadline,
                    publish_gate=_publish_gate,
                )
            else:
                _cache_put_many(pending_cache_writes, deadline=eff_deadline)
        elif _publish_gate is not None:
            committed, _ = _publish_gate.try_commit(deadline=eff_deadline)
            if not committed:
                raise CustomColumnTimeoutError()
        elif time.monotonic() > eff_deadline:
            raise CustomColumnTimeoutError()

        return results


# ---------------------------------------------------------------------------
# Async worker-thread evaluator wrapper (never blocks the request event loop)
# ---------------------------------------------------------------------------
async def evaluate_custom_columns_async(
    *,
    user_id: str,
    columns: Sequence[Mapping[str, Any]],
    symbols: Sequence[str],
    bars_by_symbol: Mapping[str, Sequence[Mapping[str, Any]]],
    metrics_by_symbol: Mapping[str, Mapping[str, Any]] | None = None,
    benchmark_bars: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    long_bars_by_symbol: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    long_benchmark_bars: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    provider_name: str = "default",
    price_treatment: str = "split_adjusted",
    timeout_seconds: float = MAX_EVAL_TIMEOUT_SECONDS,
    use_cache: bool = True,
) -> dict[str, dict[str, float | None]]:
    """Run :meth:`CustomColumnEngine.evaluate_columns` in a worker thread with a shared publish-vs-timeout gate."""
    effective_timeout = min(max(0.001, float(timeout_seconds)), MAX_EVAL_TIMEOUT_SECONDS)
    deadline = time.monotonic() + effective_timeout

    all_syms: list[str] = list(symbols)
    if benchmark_bars:
        all_syms.extend(benchmark_bars.keys())
    if long_benchmark_bars:
        all_syms.extend(long_benchmark_bars.keys())
    tz_by_symbol = preload_symbol_timezones(all_syms)

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CustomColumnTimeoutError()

    gate = _PublishDecisionGate()
    worker_task = asyncio.ensure_future(
        asyncio.to_thread(
            CustomColumnEngine.evaluate_columns,
            user_id=user_id,
            columns=columns,
            symbols=symbols,
            bars_by_symbol=bars_by_symbol,
            metrics_by_symbol=metrics_by_symbol,
            benchmark_bars=benchmark_bars,
            long_bars_by_symbol=long_bars_by_symbol,
            long_benchmark_bars=long_benchmark_bars,
            tz_by_symbol=tz_by_symbol,
            provider_name=provider_name,
            price_treatment=price_treatment,
            timeout_seconds=effective_timeout,
            deadline=deadline,
            use_cache=use_cache,
            _publish_gate=gate,
        )
    )

    try:
        done, _pending = await asyncio.wait({worker_task}, timeout=remaining)
    except asyncio.CancelledError:
        gate.try_timeout()
        worker_task.add_done_callback(_consume_background_worker_exception)
        raise

    if done:
        return await worker_task

    # Async wait timed out before worker_task resolved on the event loop:
    # resolve the race on the single shared decision gate.
    if gate.try_timeout():
        # Timeout won: worker is forbidden from writing to cache.
        worker_task.add_done_callback(_consume_background_worker_exception)
        raise CustomColumnTimeoutError()

    # Commit already won before timeout: await and return the committed result.
    return await worker_task


# ---------------------------------------------------------------------------
# Collect required benchmarks & max lookback across a user's custom columns
# ---------------------------------------------------------------------------
def inspect_columns_requirements(
    columns: Sequence[Mapping[str, Any]],
) -> tuple[set[str], int]:
    """Return ``(benchmark_symbols, max_window_days)`` needed to evaluate ``columns``."""
    benchmarks: set[str] = set()
    max_window = 0
    for col in columns:
        try:
            parsed = CustomColumnEngine.validate_spec(col.get("formula_spec"))
            benchmarks.update(parsed.benchmarks)
            if parsed.max_window_days > max_window:
                max_window = parsed.max_window_days
        except CustomColumnValidationError:
            continue
    return benchmarks, max_window


def inspect_columns_fetch_plan(
    columns: Sequence[Mapping[str, Any]],
) -> tuple[set[str], set[str], int]:
    """Return ``(standard_benchmarks, long_benchmarks, max_long_window_days)``.

    Built-in indicators always keep their 420-day bars and cache keys. Only custom columns
    with ``window_days > 252`` request separate long-window bars (and long-window benchmarks).
    """
    std_benchmarks: set[str] = set()
    long_benchmarks: set[str] = set()
    max_long_window = 0
    for col in columns:
        try:
            parsed = CustomColumnEngine.validate_spec(col.get("formula_spec"))
        except CustomColumnValidationError:
            continue
        if parsed.max_window_days > STANDARD_WINDOW_MAX_DAYS:
            long_benchmarks.update(parsed.benchmarks)
            if parsed.max_window_days > max_long_window:
                max_long_window = parsed.max_window_days
        else:
            std_benchmarks.update(parsed.benchmarks)
    return std_benchmarks, long_benchmarks, max_long_window


# ---------------------------------------------------------------------------
# PostgreSQL CRUD Service for `dalton_watchlist_custom_columns` (per-user isolated)
# ---------------------------------------------------------------------------
def _normalize_column_row(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    if out.get("column_id") is not None:
        out["column_id"] = str(out["column_id"])
    raw_spec = out.get("formula_spec")
    if isinstance(raw_spec, str):
        try:
            out["formula_spec"] = json.loads(raw_spec)
        except Exception:
            out["formula_spec"] = {}
    out["decimals"] = int(out.get("decimals", 2))
    out["is_pure_market_spec"] = bool(out.get("is_pure_market_spec", True))
    for ts_key in ("created_at", "updated_at"):
        val = out.get(ts_key)
        if isinstance(val, datetime):
            out[ts_key] = val.isoformat()
    return out


async def _acquire_custom_columns_lock(conn: Any, user_id: str) -> None:
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT pg_advisory_xact_lock(hashtext('dalton_watchlist_custom_columns'), hashtext(%s))",
            (user_id,),
        )


def _require_human_user(user_id: str) -> str:
    uid = str(user_id or "").strip()
    if not uid:
        raise CustomColumnValidationError("invalid_user", "user_id 不能为空。")
    if is_company_system_user(uid):
        raise CustomColumnValidationError(
            "company_system_forbidden",
            "自定义指标列仅限用户本人读写。",
        )
    return uid


async def list_custom_columns(
    user_id: str,
    *,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """List all personal custom columns owned by ``user_id``."""
    uid = _require_human_user(user_id)
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT column_id::text AS column_id, user_id, slug, label, description,
                       format_type, decimals, formula_spec, spec_hash, is_pure_market_spec,
                       created_at, updated_at
                FROM dalton_watchlist_custom_columns
                WHERE user_id = %s
                ORDER BY created_at ASC, slug ASC
                """,
                (uid,),
            )
            rows = await cur.fetchall()
            return [_normalize_column_row(r) for r in rows if r is not None]  # type: ignore[misc]


async def get_custom_column(
    user_id: str,
    *,
    column_id: str | None = None,
    slug: str | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Fetch a single custom column owned by ``user_id`` (strictly user-isolated)."""
    uid = _require_human_user(user_id)
    if not column_id and not slug:
        return None
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            if column_id:
                try:
                    cid = str(uuid.UUID(str(column_id).strip()))
                except ValueError:
                    return None
                await cur.execute(
                    """
                    SELECT column_id::text AS column_id, user_id, slug, label, description,
                           format_type, decimals, formula_spec, spec_hash, is_pure_market_spec,
                           created_at, updated_at
                    FROM dalton_watchlist_custom_columns
                    WHERE user_id = %s AND column_id = %s::uuid
                    """,
                    (uid, cid),
                )
            else:
                await cur.execute(
                    """
                    SELECT column_id::text AS column_id, user_id, slug, label, description,
                           format_type, decimals, formula_spec, spec_hash, is_pure_market_spec,
                           created_at, updated_at
                    FROM dalton_watchlist_custom_columns
                    WHERE user_id = %s AND slug = %s
                    """,
                    (uid, str(slug).strip()),
                )
            return _normalize_column_row(await cur.fetchone())


async def create_custom_column(
    user_id: str,
    *,
    slug: str,
    label: str,
    formula_spec: Any,
    description: str | None = None,
    format_type: str = "number",
    decimals: int = 2,
    conn: Any = None,
) -> dict[str, Any]:
    """Validate and create a new personal custom column for ``user_id`` inside an explicit transaction."""
    uid = _require_human_user(user_id)
    clean_slug = validate_slug(slug)
    clean_label = validate_label(label)
    clean_desc = validate_description(description)
    clean_fmt = validate_format_type(format_type)
    clean_dec = validate_decimals(decimals)
    # Structure + AST pre-check BEFORE acquiring any DB connection
    parsed = CustomColumnEngine.validate_spec(
        formula_spec,
        user_id=uid,
        existing_columns=None,
        self_slug=clean_slug,
    )

    async def _run(c: Any) -> dict[str, Any]:
        await _acquire_custom_columns_lock(c, uid)
        existing = await list_custom_columns(uid, conn=c)
        if len(existing) >= MAX_CUSTOM_COLUMNS_PER_USER:
            raise CustomColumnValidationError(
                "max_columns_exceeded",
                f"每位用户最多保存 {MAX_CUSTOM_COLUMNS_PER_USER} 个自定义指标列，请先删除不再使用的列。",
            )
        if any(row.get("slug") == clean_slug for row in existing):
            raise CustomColumnValidationError(
                "duplicate_slug",
                f"标识为 `{clean_slug}` 的自定义列已存在，请更换其他 slug。",
            )

        CustomColumnEngine.validate_dag_and_ownership(
            parsed,
            user_id=uid,
            existing_columns=existing,
            self_slug=clean_slug,
        )

        col_id = str(uuid.uuid4())
        now_utc = datetime.now(timezone.utc)
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                INSERT INTO dalton_watchlist_custom_columns (
                    column_id, user_id, slug, label, description,
                    format_type, decimals, formula_spec, spec_hash, is_pure_market_spec,
                    created_at, updated_at
                )
                VALUES (
                    %s::uuid, %s, %s, %s, %s,
                    %s, %s, %s::jsonb, %s, %s,
                    %s, %s
                )
                RETURNING column_id::text AS column_id, user_id, slug, label, description,
                          format_type, decimals, formula_spec, spec_hash, is_pure_market_spec,
                          created_at, updated_at
                """,
                (
                    col_id,
                    uid,
                    clean_slug,
                    clean_label,
                    clean_desc,
                    clean_fmt,
                    clean_dec,
                    json.dumps(parsed.canonical_spec, ensure_ascii=False),
                    parsed.spec_hash,
                    parsed.is_pure_market_spec,
                    now_utc,
                    now_utc,
                ),
            )
            inserted = await cur.fetchone()
            return _normalize_column_row(inserted) or {
                "column_id": col_id,
                "user_id": uid,
                "slug": clean_slug,
                "label": clean_label,
                "description": clean_desc,
                "format_type": clean_fmt,
                "decimals": clean_dec,
                "formula_spec": parsed.canonical_spec,
                "spec_hash": parsed.spec_hash,
                "is_pure_market_spec": parsed.is_pure_market_spec,
                "created_at": now_utc.isoformat(),
                "updated_at": now_utc.isoformat(),
            }

    if conn is not None:
        return await _run(conn)
    async with get_db_connection() as c, c.transaction():
        return await _run(c)


async def update_custom_column(
    user_id: str,
    column_id: str,
    *,
    label: str | None = None,
    description: str | None = None,
    description_set: bool = False,
    format_type: str | None = None,
    decimals: int | None = None,
    formula_spec: Any = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Rename or update a personal custom column owned by ``user_id`` inside an explicit transaction."""
    uid = _require_human_user(user_id)
    try:
        cid = str(uuid.UUID(str(column_id).strip()))
    except ValueError as exc:
        raise CustomColumnNotFoundError("自定义列 ID 格式无效。") from exc

    # Validate inputs and AST structure BEFORE acquiring any DB connection
    validated_label = validate_label(label) if label is not None else None
    validated_desc = (
        validate_description(description) if (description is not None or description_set) else None
    )
    validated_fmt = validate_format_type(format_type) if format_type is not None else None
    validated_dec = validate_decimals(decimals) if decimals is not None else None
    parsed_new: ParsedFormulaSpec | None = (
        CustomColumnEngine.validate_spec(formula_spec, user_id=uid, existing_columns=None)
        if formula_spec is not None
        else None
    )

    async def _run(c: Any) -> dict[str, Any]:
        await _acquire_custom_columns_lock(c, uid)
        existing = await list_custom_columns(uid, conn=c)
        target = next((row for row in existing if row.get("column_id") == cid), None)
        if target is None:
            raise CustomColumnNotFoundError("未找到对应的自定义指标列。")

        new_label = validated_label if validated_label is not None else str(target["label"])
        new_desc = (
            validated_desc
            if (description is not None or description_set)
            else target.get("description")
        )
        new_fmt = (
            validated_fmt
            if validated_fmt is not None
            else str(target.get("format_type") or "number")
        )
        new_dec = (
            validated_dec if validated_dec is not None else int(target.get("decimals", 2))
        )

        new_spec = target["formula_spec"]
        new_hash = str(target["spec_hash"])
        new_pure = bool(target.get("is_pure_market_spec", True))
        if parsed_new is not None:
            CustomColumnEngine.validate_dag_and_ownership(
                parsed_new,
                user_id=uid,
                existing_columns=existing,
                self_slug=str(target["slug"]),
            )
            new_spec = parsed_new.canonical_spec
            new_hash = parsed_new.spec_hash
            new_pure = parsed_new.is_pure_market_spec

        now_utc = datetime.now(timezone.utc)
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                UPDATE dalton_watchlist_custom_columns
                SET label = %s,
                    description = %s,
                    format_type = %s,
                    decimals = %s,
                    formula_spec = %s::jsonb,
                    spec_hash = %s,
                    is_pure_market_spec = %s,
                    updated_at = %s
                WHERE user_id = %s AND column_id = %s::uuid
                RETURNING column_id::text AS column_id, user_id, slug, label, description,
                          format_type, decimals, formula_spec, spec_hash, is_pure_market_spec,
                          created_at, updated_at
                """,
                (
                    new_label,
                    new_desc,
                    new_fmt,
                    new_dec,
                    json.dumps(new_spec, ensure_ascii=False),
                    new_hash,
                    new_pure,
                    now_utc,
                    uid,
                    cid,
                ),
            )
            updated = await cur.fetchone()
            if updated is None:
                raise CustomColumnNotFoundError("未找到对应的自定义指标列。")
            return _normalize_column_row(updated)  # type: ignore[return-value]

    if conn is not None:
        return await _run(conn)
    async with get_db_connection() as c, c.transaction():
        return await _run(c)


async def delete_custom_column(
    user_id: str,
    column_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any]:
    """Delete a personal custom column owned by ``user_id`` inside an explicit transaction."""
    uid = _require_human_user(user_id)
    try:
        cid = str(uuid.UUID(str(column_id).strip()))
    except ValueError as exc:
        raise CustomColumnNotFoundError("自定义列 ID 格式无效。") from exc

    async def _run(c: Any) -> dict[str, Any]:
        await _acquire_custom_columns_lock(c, uid)
        existing = await list_custom_columns(uid, conn=c)
        target = next((row for row in existing if row.get("column_id") == cid), None)
        if target is None:
            raise CustomColumnNotFoundError("未找到对应的自定义指标列。")

        target_slug = str(target["slug"])
        dependents = sorted(
            str(row["slug"])
            for row in existing
            if row.get("column_id") != cid
            and target_slug in _extract_custom_refs_from_raw(row.get("formula_spec"))
        )
        if dependents:
            raise CustomColumnValidationError(
                "column_in_use",
                f"无法删除自定义列 `{target_slug}`，以下自定义列正在引用它：{', '.join(dependents)}。请先修改或删除这些依赖列。",
            )

        async with c.cursor() as cur:
            await cur.execute(
                """
                DELETE FROM dalton_watchlist_custom_columns
                WHERE user_id = %s AND column_id = %s::uuid
                """,
                (uid, cid),
            )
        from src.dalton.watchlist.views import cleanup_custom_column_from_views

        cleaned_views = await cleanup_custom_column_from_views(uid, target_slug, conn=c)
        return {
            "ok": True,
            "deleted": True,
            "column_id": cid,
            "slug": target_slug,
            "cleaned_views": cleaned_views,
        }

    if conn is not None:
        return await _run(conn)
    async with get_db_connection() as c, c.transaction():
        return await _run(c)


__all__ = [
    "ALLOWED_BINARY_OPS",
    "ALLOWED_FORMAT_TYPES",
    "ALLOWED_SERIES_OPS",
    "BENCHMARK_SERIES_OPS",
    "BUILTIN_NUMERIC_COLUMNS",
    "CONST_ABS_LIMIT",
    "CUSTOM_COL_CACHE_MAX_ENTRIES",
    "CUSTOM_COL_CACHE_TTL_SECONDS",
    "CUSTOM_REF_PREFIX",
    "BinaryOpNode",
    "ColRefNode",
    "ConstNode",
    "CustomColumnEngine",
    "CustomColumnNotFoundError",
    "CustomColumnTimeoutError",
    "CustomColumnValidationError",
    "DIV_ZERO_EPSILON",
    "ExprNode",
    "LIVE_OR_VALUATION_BUILTIN_COLUMNS",
    "MAX_AST_DEPTH",
    "MAX_AST_NODES",
    "MAX_BARS_PER_SERIES",
    "MAX_BENCHMARKS_PER_FORMULA",
    "MAX_CUSTOM_COLUMNS_PER_USER",
    "MAX_EVAL_TIMEOUT_SECONDS",
    "MAX_SYMBOLS_PER_EVAL",
    "MAX_WINDOW_DAYS",
    "MIN_WINDOW_DAYS",
    "PURE_MARKET_BUILTIN_COLUMNS",
    "ParsedFormulaSpec",
    "SINGLE_SERIES_OPS",
    "STANDARD_WINDOW_MAX_DAYS",
    "SeriesOpNode",
    "USER_ENRICHED_BUILTIN_COLUMNS",
    "_clear_custom_column_cache_for_tests",
    "build_custom_column_cache_key",
    "create_custom_column",
    "delete_custom_column",
    "detect_dag_and_toposort",
    "evaluate_custom_columns_async",
    "get_custom_column",
    "inspect_columns_fetch_plan",
    "inspect_columns_requirements",
    "list_custom_columns",
    "preload_symbol_timezones",
    "update_custom_column",
    "validate_decimals",
    "validate_description",
    "validate_format_type",
    "validate_label",
    "validate_slug",
]
