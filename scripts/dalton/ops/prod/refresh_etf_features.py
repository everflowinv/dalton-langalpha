#!/usr/bin/env python3
"""Offline ETF characteristics cache refresher for Everflow T76 (us-etf-monthly-flows).

Runs inside the backend container outside the notification send path::

    docker exec <backend> .venv/bin/python scripts/dalton/ops/prod/refresh_etf_features.py
    docker exec <backend> .venv/bin/python scripts/dalton/ops/prod/refresh_etf_features.py --dry-run --limit 50

Pulls TradingView ETF data via ``etf_monthly_flows_tracker.py``, finds ETFs in the
top-N by Modified Dietz net-inflow ratio that lack a trusted cached characteristic in
``config/etf_characteristics.json``, generates one-sentence Chinese descriptions
in-process via ``dalton_complete`` (the service function behind ``internal_llm_router``)
under the primary admin user, cleans them to plain text (<= 35 chars), and atomically
merges successful results back to the cache file (mode 0o644).
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any
from uuid import uuid4

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

TRACKER_SCRIPT_PATH = (
    REPO_ROOT / "scripts" / "dalton" / "data_assets" / "scripts" / "etf_monthly_flows_tracker.py"
)
CACHE_REL_PATH = Path("config") / "etf_characteristics.json"
PREFERRED_LLM_MODEL = "gemini-4-hydrogen-high-oauth"
DEFAULT_LIMIT = 50
DEFAULT_MIN_AUM = 1_000_000_000.0
DEFAULT_PER_ETF_TIMEOUT_S = 30.0
MAX_FEATURE_CHARS = 35
MIN_FEATURE_CHARS = 4
MAX_NAME_CHARS = 120

FEATURE_SYSTEM_PROMPT = (
    "你是一位资深 ETF 分析师。请用一句话（35 字以内，中文）准确阐明该 ETF 的底层核心资产、"
    "策略机制或独特特点，说明名称背后的投资实质。"
    "只输出这句话本身，不要包含标的代码、编号、引号、换行、链接、HTML 标签或「特点：」等前缀。"
)

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_FEATURE_PREFIX_RE = re.compile(
    r"^(?:[•·]\s*|-\s+)?(?:一句话特点|核心特点|主要特点|特点|简介|核心|概述|总结|说明)\s*[：:]\s*"
)
_FORBIDDEN_OUTPUT_RE = re.compile(
    r"(?:[<>`*_#|\r\n\x00-\x1f\x7f]|\]\(|http|www\.)",
    re.IGNORECASE,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RefreshSummary:
    added: int = 0
    skipped: int = 0
    failed: int = 0
    candidates: tuple[dict[str, str], ...] = ()
    cache_unreadable: bool = False


def load_tracker_module(tracker_path: Path = TRACKER_SCRIPT_PATH) -> Any:
    """Import ``etf_monthly_flows_tracker.py`` directly by file path."""
    spec = importlib.util.spec_from_file_location("_dalton_etf_monthly_flows_tracker", tracker_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 ETF 追踪脚本：{tracker_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def default_cache_path() -> Path:
    """Resolve production/default ``config/etf_characteristics.json`` under backend data root."""
    from src.dalton.data_jobs.container_runner import build_path_map

    return build_path_map().backend_data_root / CACHE_REL_PATH


def select_internal_llm_model() -> str | None:
    """Select the lowest-cost allowed OAuth model from ``dalton.yaml`` ``internal_llm.allowed_models``."""
    from src.dalton.settings import get_dalton_config

    raw_allowed = get_dalton_config().internal_llm.allowed_models
    allowed = [str(m).strip() for m in (raw_allowed or ()) if str(m).strip()]
    if not allowed:
        return None
    if PREFERRED_LLM_MODEL in allowed:
        return PREFERRED_LLM_MODEL
    return allowed[0]


def _sanitize_name(raw_name: str, *, fallback_ticker: str) -> str:
    cleaned = _CONTROL_CHARS_RE.sub(" ", str(raw_name or ""))
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > MAX_NAME_CHARS:
        cleaned = cleaned[:MAX_NAME_CHARS].rstrip()
    return cleaned or fallback_ticker


def clean_etf_feature_text(
    raw_text: str | None,
    *,
    ticker: str = "",
    max_chars: int = MAX_FEATURE_CHARS,
) -> str | None:
    """Validate and trim model output; discard on any suspicious markup, link, newline, or > max_chars."""
    if not isinstance(raw_text, str):
        return None
    text = raw_text.strip()
    if not text:
        return None
    if _FORBIDDEN_OUTPUT_RE.search(text):
        return None

    text = text.strip(" \t\"'“”‘’•·")
    cleaned_ticker = str(ticker or "").strip()
    ticker_prefix_re = (
        re.compile(rf"^{re.escape(cleaned_ticker)}\s*[：:·\-—]\s*", re.IGNORECASE)
        if cleaned_ticker
        else None
    )
    for _ in range(3):
        prev = text
        text = _FEATURE_PREFIX_RE.sub("", text).strip(" \t\"'“”‘’")
        if ticker_prefix_re is not None:
            text = ticker_prefix_re.sub("", text).strip(" \t\"'“”‘’")
        if text == prev:
            break

    text = text.rstrip("。").strip()
    if _FORBIDDEN_OUTPUT_RE.search(text):
        return None
    if len(text) < MIN_FEATURE_CHARS:
        return None
    if max_chars > 0 and len(text) > max_chars:
        return None
    return text


def _is_empty_cache_value(val: Any) -> bool:
    return val is None or (isinstance(val, str) and not val.strip())


def _find_cache_entry_key(raw_cache: Mapping[str, Any], ticker: str) -> tuple[str | None, bool]:
    """Return ``(matching_key, has_nonempty_value)`` for ``ticker`` without mutating ``raw_cache``."""
    target = str(ticker or "").strip().upper()
    if not target:
        return None, False
    if target in raw_cache:
        return target, not _is_empty_cache_value(raw_cache[target])
    empty_match: str | None = None
    for k, v in raw_cache.items():
        if isinstance(k, str) and k.strip().upper() == target:
            if not _is_empty_cache_value(v):
                return k, True
            if empty_match is None:
                empty_match = k
    return empty_match, False


def read_characteristics_cache(cache_path: Path) -> dict[str, Any] | None:
    """Read raw JSON object from ``config/etf_characteristics.json`` without filtering/normalizing keys.

    Returns:
    - ``{}`` if the file does not yet exist (safe to create).
    - Raw ``dict[str, Any]`` if the file is a valid JSON object.
    - ``None`` if the file exists but is a symlink, unreadable, empty, invalid JSON,
      or has a non-object root (callers must refuse to overwrite it).
    """
    if cache_path.is_symlink():
        logger.warning("缓存路径是软链接，拒绝读写：%s", cache_path)
        return None
    if not cache_path.exists():
        return {}
    if not cache_path.is_file():
        logger.warning("缓存路径不是常规文件，拒绝读写：%s", cache_path)
        return None
    try:
        raw_text = cache_path.read_text(encoding="utf-8")
    except Exception as exc:
        logger.warning("读取缓存文件失败（%s），拒绝覆盖：%s", exc, cache_path)
        return None
    if not raw_text.strip():
        logger.warning("缓存文件为空，拒绝覆盖：%s", cache_path)
        return None
    try:
        parsed = json.loads(raw_text)
    except Exception as exc:
        logger.warning("缓存文件 JSON 解析失败（%s），拒绝覆盖：%s", exc, cache_path)
        return None
    if not isinstance(parsed, dict):
        logger.warning(
            "缓存文件根节点类型为 %s 而非对象，拒绝覆盖：%s",
            type(parsed).__name__,
            cache_path,
        )
        return None
    return parsed


def write_characteristics_cache_atomic(
    cache_path: Path,
    new_features: Mapping[str, str],
) -> int | None:
    """Merge ``new_features`` into latest raw JSON object atomically (mode 0o644).

    Never alters existing keys or overwrites any non-empty value. Returns the
    number of newly written tickers, or ``None`` if the cache file is unreadable.
    """
    if not new_features:
        return 0
    existing = read_characteristics_cache(cache_path)
    if existing is None:
        return None

    merged: dict[str, Any] = dict(existing)
    written = 0
    for ticker, feature in new_features.items():
        key = str(ticker).strip().upper()
        val = str(feature).strip()
        if not key or not val:
            continue
        existing_key, has_nonempty = _find_cache_entry_key(merged, key)
        if has_nonempty:
            continue
        merged[existing_key if existing_key is not None else key] = val
        written += 1

    if written == 0:
        return 0

    encoded = (json.dumps(merged, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=cache_path.parent,
            prefix=f".{cache_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(encoded)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, cache_path)
        tmp_path = None
        return written
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


async def refresh_etf_features(
    *,
    cache_path: Path,
    limit: int = DEFAULT_LIMIT,
    window: str = "1M",
    min_aum: float = DEFAULT_MIN_AUM,
    dry_run: bool = False,
    per_etf_timeout_s: float = DEFAULT_PER_ETF_TIMEOUT_S,
    tracker_mod: Any = None,
    complete_fn: Callable[..., Any] | None = None,
    admin_user_id_fn: Callable[..., Any] | None = None,
    model_name: str | None = None,
) -> RefreshSummary:
    """Fetch top-N ETFs, generate missing characteristics via internal LLM, and update cache."""
    if limit <= 0:
        raise ValueError("--limit 必须为正整数")

    existing_cache = read_characteristics_cache(cache_path)
    if existing_cache is None:
        return RefreshSummary(cache_unreadable=True)

    tracker = tracker_mod if tracker_mod is not None else load_tracker_module()
    records = tracker.fetch_etf_data(window=window)
    top_df = tracker.calculate_top_etfs(
        records,
        min_beginning_aum=min_aum,
        top_n=limit,
    )

    candidates: list[dict[str, str]] = []
    seen_tickers: set[str] = set()
    skipped = 0

    for _, row in top_df.iterrows():
        ticker = str(row.get("ticker") or "").strip().upper()
        if not ticker or ticker in seen_tickers:
            continue
        seen_tickers.add(ticker)

        _, has_nonempty = _find_cache_entry_key(existing_cache, ticker)
        if has_nonempty:
            skipped += 1
            continue

        raw_desc = str(row.get("description") or "").strip()
        candidates.append(
            {
                "ticker": ticker,
                "name": _sanitize_name(raw_desc, fallback_ticker=ticker),
                "category": str(tracker.infer_strategy_tag(ticker, raw_desc)),
            }
        )

    if dry_run or not candidates:
        return RefreshSummary(
            added=0,
            skipped=skipped,
            failed=0,
            candidates=tuple(candidates),
        )

    selected_model = (model_name or "").strip() or select_internal_llm_model()
    if not selected_model:
        raise RuntimeError("dalton.yaml 的 internal_llm.allowed_models 未配置可用模型")

    resolve_admin = admin_user_id_fn
    if resolve_admin is None:
        from src.dalton.access_tiers import get_primary_admin_user_id

        resolve_admin = get_primary_admin_user_id
    primary_admin_id = str((await resolve_admin()) or "").strip()
    if not primary_admin_id:
        raise RuntimeError("未配置主管理员账号，无法调用内部模型服务")

    invoke_llm = complete_fn
    if invoke_llm is None:
        from src.dalton.llm.complete import dalton_complete

        invoke_llm = dalton_complete

    run_tag = uuid4().hex[:12]
    generated: dict[str, str] = {}
    failed = 0

    for item in candidates:
        ticker = item["ticker"]
        user_prompt = (
            f"标的代码: {ticker}\n"
            f"官方名称: {item['name']}\n"
            f"分类: {item['category']}"
        )
        try:
            result = await asyncio.wait_for(
                invoke_llm(
                    user_id=primary_admin_id,
                    system_prompt=FEATURE_SYSTEM_PROMPT,
                    user_prompt=user_prompt,
                    model=selected_model,
                    slot="background",
                    purpose="etf_characteristics_refresh",
                    timeout_s=per_etf_timeout_s,
                    ignore_custom_models=True,
                    invocation_id=f"etf-refresh:{run_tag}:{ticker}",
                ),
                timeout=per_etf_timeout_s,
            )
        except Exception as exc:
            logger.warning("生成 ETF %s 特点失败：%s", ticker, exc)
            failed += 1
            continue

        if not getattr(result, "ok", False):
            logger.warning(
                "生成 ETF %s 特点返回非 ok（status=%s）：%s",
                ticker,
                getattr(result, "status", "unknown"),
                getattr(result, "error", None),
            )
            failed += 1
            continue

        cleaned = clean_etf_feature_text(getattr(result, "text", None), ticker=ticker)
        if not cleaned:
            logger.warning("ETF %s 模型输出清洗后不合格，已丢弃", ticker)
            failed += 1
            continue
        generated[ticker] = cleaned

    written = 0
    if generated:
        written_res = write_characteristics_cache_atomic(cache_path, generated)
        if written_res is None:
            return RefreshSummary(
                added=0,
                skipped=skipped,
                failed=failed + len(generated),
                candidates=tuple(candidates),
                cache_unreadable=True,
            )
        written = written_res
        skipped += len(generated) - written

    return RefreshSummary(
        added=written,
        skipped=skipped,
        failed=failed,
        candidates=tuple(candidates),
    )


async def _run_cli(args: argparse.Namespace) -> int:
    cache_path = Path(args.cache_path) if args.cache_path else default_cache_path()
    pool = None
    if not args.dry_run:
        from src.server.database.pool import get_or_create_pool

        pool = get_or_create_pool()
        await pool.open()
    try:
        summary = await refresh_etf_features(
            cache_path=cache_path,
            limit=args.limit,
            window=args.window,
            min_aum=args.min_aum,
            dry_run=args.dry_run,
            per_etf_timeout_s=args.per_etf_timeout,
        )
    finally:
        if pool is not None:
            await pool.close()

    if summary.cache_unreadable:
        print(f"ERROR: 缓存文件不可读或格式非法，已拒绝覆盖：{cache_path}", file=sys.stderr)
        print(f"新增 {summary.added} 条 / 跳过 {summary.skipped} 条 / 失败 {summary.failed} 条")
        return 1

    if args.dry_run:
        print(f"[dry-run] 待生成 {len(summary.candidates)} 条（不调用模型、不写缓存）：")
        for item in summary.candidates:
            print(f"  - {item['ticker']} | {item['name']} | {item['category']}")

    print(f"新增 {summary.added} 条 / 跳过 {summary.skipped} 条 / 失败 {summary.failed} 条")
    if summary.failed > 0 and summary.added == 0:
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="离线补全美股 ETF 月报特点缓存（config/etf_characteristics.json）",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"期初规模门槛下净流入占比前 N 只（默认 {DEFAULT_LIMIT}）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印将生成的条目，不调用模型、不写缓存文件",
    )
    parser.add_argument(
        "--window",
        default="1M",
        choices=["1M", "1Y"],
        help="统计时间窗口（默认 1M）",
    )
    parser.add_argument(
        "--min-aum",
        type=float,
        default=DEFAULT_MIN_AUM,
        help="期初规模门槛（USD，默认 10 亿）",
    )
    parser.add_argument(
        "--cache-path",
        default=None,
        help="缓存文件路径覆盖（默认 <backend_data_root>/config/etf_characteristics.json）",
    )
    parser.add_argument(
        "--per-etf-timeout",
        type=float,
        default=DEFAULT_PER_ETF_TIMEOUT_S,
        help=f"单只 ETF 模型调用时限（秒，默认 {DEFAULT_PER_ETF_TIMEOUT_S:.0f}）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = build_parser().parse_args(argv)
    return asyncio.run(_run_cli(args))


if __name__ == "__main__":
    sys.exit(main())
