"""Core data-layer MCP gateway tools (Step 3: 8 core tools + optional plugin loader).

Registers 8 core-universal read-only tools on the stateless Dalton ``MCPServer``:
- Research library (via ``dalton-research-host`` ``/mcp/federated``):
  ``research_search``, ``research_read``
- Public market, fundamental, SEC, and macro data (direct in-process calls,
  never waking a sandbox):
  ``get_market_data``, ``get_financials``, ``sec_filings``, ``get_macro_data``
- Standard MCP retrieval tools:
  ``search``, ``fetch``

All tools:
- Execute through ``guards.run_tool`` (scope, tiered Redis limits, 28s timeout,
  24,000-char cap, structured error handling, audit logging).
- Carry ``ToolAnnotations(readOnlyHint=True, destructiveHint=False, ...)``.
- Contain zero deployment-specific or single-vendor identifiers.
- Delegate optional extension tools to ``load_mcp_gateway_plugins`` via
  ``DALTON_EXTRA_PLUGINS_DIR``.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
from datetime import date, timedelta
import functools
import http.client
import logging
import socket
import time
from typing import Any, Literal
import urllib.error
from urllib.parse import quote

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from src.dalton.capabilities import enabled_extra_plugin_dalton_specs
from src.dalton.mcp_gateway.agent_tools import (
    _dalton_url,
    list_visible_reports_and_cards,
    read_visible_report_or_card,
    read_visible_workspace_file,
)
from src.dalton.mcp_gateway.guards import (
    DEFAULT_SLICE_CHARS,
    MAX_SLICE_CHARS,
    McpToolError,
    run_tool,
    slice_text,
)
from src.dalton.mcp_gateway.research_client import (
    ResearchHostClient,
    enabled_mcp_gateway_readable_prefixes,
    extract_research_document_page,
    get_research_host_client,
    load_mcp_gateway_plugins,
)
from src.dalton.mcp_gateway.server import current_mcp_principal

logger = logging.getLogger(__name__)

MAX_RESEARCH_SEARCH_LIMIT: int = 15
MAX_DAILY_BARS_LIMIT: int = 252
MAX_FINANCIAL_PERIODS: int = 20
MAX_MACRO_LIMIT: int = 252
DEFAULT_SEC_FORM_TYPES: tuple[str, ...] = ("10-K", "10-Q", "8-K")

_BLOCKING_IO_MAX_WORKERS: int = 8
_BLOCKING_IO_TIMEOUT_SECONDS: float = 25.0
_blocking_executor: concurrent.futures.ThreadPoolExecutor | None = None

_BUILTIN_READABLE_LIBRARY_PREFIXES: frozenset[str] = frozenset({"wiki"})


def _get_blocking_executor() -> concurrent.futures.ThreadPoolExecutor:
    """Return the dedicated bounded thread pool for synchronous upstream I/O."""
    global _blocking_executor
    if _blocking_executor is None:
        _blocking_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=_BLOCKING_IO_MAX_WORKERS,
            thread_name_prefix="dalton-mcp-blocking",
        )
    return _blocking_executor


async def _run_blocking(fn: Any, /, *args: Any, **kwargs: Any) -> Any:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        _get_blocking_executor(),
        functools.partial(fn, *args, **kwargs),
    )


def _is_timeout_exception(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(
        exc.reason, (TimeoutError, socket.timeout)
    ):
        return True
    return False


def _readable_library_prefixes() -> frozenset[str]:
    """Return document prefixes that ``/mcp/federated`` ``read`` can retrieve as text."""
    prefixes = set(_BUILTIN_READABLE_LIBRARY_PREFIXES)
    for spec in enabled_extra_plugin_dalton_specs():
        rc = spec.research_connector
        if rc is not None and rc.prefixes:
            for pref in rc.prefixes:
                clean_pref = str(pref or "").strip().rstrip(":").lower()
                if clean_pref and clean_pref != "image":
                    prefixes.add(clean_pref)
    for pref in enabled_mcp_gateway_readable_prefixes():
        if pref and pref != "image":
            prefixes.add(pref)
    return frozenset(prefixes)


def _is_fetchable_library_doc_id(doc_id: str) -> bool:
    """Return True only when ``fetch('lib:' + doc_id)`` can read ``doc_id`` via federated read."""
    clean = str(doc_id or "").strip()
    if ":" not in clean:
        return False
    prefix, remainder = clean.split(":", 1)
    prefix = prefix.strip().lower()
    if not prefix or not remainder.strip():
        return False
    return prefix in _readable_library_prefixes()

_PERIOD_TO_TRADING_DAYS: dict[str, int] = {
    "1w": 5,
    "2w": 10,
    "1m": 22,
    "3m": 63,
    "6m": 126,
    "1y": 252,
}

_MARKET_OVERVIEW_REGIONS: frozenset[str] = frozenset(
    {"us", "cn", "hk", "jp", "uk", "eu", "global"}
)

_YIELD_CURVE_SERIES: tuple[tuple[str, str], ...] = (
    ("DGS3MO", "3M"),
    ("DGS2", "2Y"),
    ("DGS5", "5Y"),
    ("DGS10", "10Y"),
    ("DGS30", "30Y"),
)

_READ_ONLY_DATA_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)


# ---------------------------------------------------------------------------
# Internal Helpers: Federated Research Search & Read
# ---------------------------------------------------------------------------


def _resolve_client(override: ResearchHostClient | None) -> ResearchHostClient:
    return override if override is not None else get_research_host_client()


def _normalize_doc_id(raw_id: Any, source: str) -> str:
    text = str(raw_id or "").strip()
    if not text:
        return ""
    if ":" in text:
        return text
    clean_src = str(source or "research").strip().lower() or "research"
    return f"{clean_src}:{text}"


def _extract_hit(item: dict[str, Any], default_source: str) -> dict[str, Any] | None:
    src = str(item.get("source") or default_source or "research").strip().lower()
    raw_id = item.get("doc_id") or item.get("document_id") or item.get("id")
    doc_id = _normalize_doc_id(raw_id, src)
    if not doc_id:
        return None
    title = str(item.get("title") or item.get("title_cn") or doc_id).strip()[:300]
    date_val = str(
        item.get("date")
        or item.get("publish_time")
        or item.get("published_at")
        or item.get("created_at")
        or ""
    ).strip()[:32]
    ticker_val = item.get("ticker")
    if isinstance(ticker_val, list):
        ticker_str = ", ".join(str(t).strip() for t in ticker_val[:5] if str(t).strip()) or None
    else:
        ticker_str = str(ticker_val).strip() if ticker_val else None
    snippet = str(
        item.get("snippet")
        or item.get("summary")
        or item.get("excerpt")
        or item.get("preview")
        or ""
    ).strip()[:300]
    raw_score = item.get("score")
    if raw_score is None:
        raw_score = item.get("rrf_score")
    score_val: float | None = None
    if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
        score_val = round(float(raw_score), 6)
    hit: dict[str, Any] = {
        "doc_id": doc_id,
        "source": src,
        "title": title,
        "date": date_val or None,
        "ticker": ticker_str,
        "snippet": snippet,
        "score": score_val,
    }
    if isinstance(item.get("url"), str) and item["url"].strip():
        hit["url"] = item["url"].strip()
    return hit


def _normalize_federated_search_payload(
    payload: dict[str, Any],
    *,
    requested_source: str,
    limit: int,
    include_top_level_blocks: bool = True,
) -> dict[str, Any]:
    """Normalize ``/mcp/federated`` search output, preserving partial-timeout metadata."""
    source_status = payload.get("source_status")
    timed_out_sources: list[str] = []
    if isinstance(source_status, dict):
        for src_name, info in source_status.items():
            if not isinstance(info, dict):
                continue
            st = str(info.get("status") or "").strip().lower()
            if st in ("timeout", "timed_out"):
                timed_out_sources.append(str(src_name))

    raw_hits: list[tuple[dict[str, Any], str]] = []
    top_results = payload.get("results")
    if isinstance(top_results, list):
        for item in top_results:
            if isinstance(item, dict):
                raw_hits.append((item, str(item.get("source") or requested_source)))

    # Include results from top-level per-source blocks returned by federated fanout
    # (omitted for standard `search`, where only federated-readable local hits are fetchable).
    if include_top_level_blocks and isinstance(source_status, dict):
        for src_name in source_status:
            block = payload.get(src_name)
            if isinstance(block, dict) and isinstance(block.get("results"), list):
                for item in block["results"]:
                    if isinstance(item, dict):
                        raw_hits.append((item, str(src_name)))

    hits: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item, default_src in raw_hits:
        normalized = _extract_hit(item, default_src)
        if normalized is None:
            continue
        did = normalized["doc_id"]
        if did in seen_ids:
            continue
        seen_ids.add(did)
        hits.append(normalized)
        if len(hits) >= limit:
            break

    status_raw = str(payload.get("status") or "").strip().lower()
    if not payload.get("ok", True) and not hits and status_raw not in ("partial", "empty"):
        err_code = str(payload.get("error_code") or "").strip().lower()
        if err_code == "capability_disabled":
            raise McpToolError(
                "capability_disabled",
                "请求的数据源当前未启用或不可用。",
                retryable=False,
            )
        if status_raw == "bad_request":
            raise McpToolError(
                "invalid_argument",
                str(payload.get("error") or "检索参数无效。"),
                retryable=False,
            )
        raise McpToolError(
            "upstream_error",
            str(payload.get("error") or "研究库检索失败，请稍后重试。"),
            retryable=True,
            retry_after_s=5,
        )

    out_status = "partial" if (status_raw == "partial" or timed_out_sources) else (
        "ok" if hits else "empty"
    )
    return {
        "source": requested_source,
        "status": out_status,
        "hits": hits,
        "partial_sources_timed_out": timed_out_sources,
    }


async def _run_federated_search(
    *,
    client: ResearchHostClient,
    user_id: str,
    query: str,
    source: str = "all",
    ticker: str | None = None,
    date_from: str | None = None,
    limit: int = 10,
    include_top_level_blocks: bool = True,
    media: str | None = None,
) -> dict[str, Any]:
    cleaned_query = str(query or "").strip()
    cleaned_ticker = str(ticker).strip().upper() if ticker else None
    if not cleaned_query and not cleaned_ticker:
        raise McpToolError("invalid_argument", "query 或 ticker 至少提供一项。")

    safe_limit = max(1, min(int(limit), MAX_RESEARCH_SEARCH_LIMIT))
    clean_source = str(source or "all").strip().lower() or "all"

    arguments: dict[str, Any] = {
        "query": cleaned_query,
        "limit": safe_limit,
    }
    if cleaned_ticker:
        arguments["ticker"] = cleaned_ticker
    if date_from and str(date_from).strip():
        arguments["start"] = str(date_from).strip()
    params: dict[str, Any] = {}
    if clean_source != "all":
        params["sources"] = [clean_source]
    if media:
        params["media"] = media
    if params:
        arguments["params"] = params

    payload = await client.call_tool(
        "federated",
        "search",
        arguments,
        user_id=user_id,
    )
    return _normalize_federated_search_payload(
        payload,
        requested_source=clean_source,
        limit=safe_limit,
        include_top_level_blocks=include_top_level_blocks,
    )


async def _run_federated_read(
    *,
    client: ResearchHostClient,
    user_id: str,
    doc_id: str,
    offset_chars: int = 0,
    max_chars: int = DEFAULT_SLICE_CHARS,
) -> dict[str, Any]:
    clean_doc_id = str(doc_id or "").strip()
    if not clean_doc_id or ":" not in clean_doc_id:
        raise McpToolError(
            "invalid_argument",
            "doc_id 格式无效，需包含数据源前缀（例如 <source>:<id>）。",
        )
    safe_offset = max(0, int(offset_chars))
    safe_max = max(1, min(int(max_chars), MAX_SLICE_CHARS))

    payload = await client.call_tool(
        "federated",
        "read",
        {
            "document": clean_doc_id,
            "params": {"offset": safe_offset, "max_chars": safe_max},
        },
        user_id=user_id,
    )

    if not payload.get("ok", True):
        status_raw = str(payload.get("status") or "").strip().lower()
        err_code = str(payload.get("error_code") or "").strip().lower()
        if err_code == "capability_disabled":
            raise McpToolError(
                "capability_disabled",
                "该文档所属数据源当前未启用或不可用。",
                retryable=False,
            )
        if status_raw in ("not_found", "empty"):
            raise McpToolError("not_found", "未找到对应研究文档或无权访问。")
        if status_raw == "bad_request":
            raise McpToolError(
                "invalid_argument",
                str(payload.get("error") or "doc_id 格式无效。"),
            )
        raise McpToolError(
            "upstream_error",
            str(payload.get("error") or "读取研究文档失败，请稍后重试。"),
            retryable=True,
            retry_after_s=5,
        )

    page = extract_research_document_page(
        payload,
        offset_chars=safe_offset,
        max_chars=safe_max,
    )
    primary = page["primary"]
    meta_node = page["metadata"]
    prefix = clean_doc_id.split(":", 1)[0].strip().lower()
    source_name = str(
        primary.get("source")
        or meta_node.get("source")
        or payload.get("source")
        or prefix
    ).strip().lower()
    title = str(
        primary.get("title")
        or meta_node.get("title")
        or primary.get("title_cn")
        or meta_node.get("title_cn")
        or payload.get("title")
        or clean_doc_id
    ).strip()
    date_val = str(
        primary.get("date")
        or primary.get("publish_time")
        or meta_node.get("date")
        or meta_node.get("publish_time")
        or payload.get("date")
        or ""
    ).strip() or None

    metadata: dict[str, Any] = {}
    for k, v in meta_node.items():
        if v is not None:
            metadata[str(k)] = v
    for k in (
        "author",
        "publisher",
        "original_source",
        "ticker",
        "company",
        "sector",
        "tags",
        "url",
        "total_chars",
        "content_chars",
    ):
        val = primary.get(k) if primary.get(k) is not None else payload.get(k)
        if val is not None and k not in metadata:
            metadata[k] = val

    return {
        "doc_id": clean_doc_id,
        "source": source_name,
        "title": title,
        "date": date_val,
        "metadata": metadata,
        "content_slice": page["content_slice"],
        "offset_chars": page["offset_chars"],
        "next_offset_chars": page["next_offset_chars"],
        "truncated": page["truncated"],
    }


# ---------------------------------------------------------------------------
# Internal Helpers: In-Process Market, Financials, SEC & Macro
# ---------------------------------------------------------------------------


def _compact_quote_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "symbol": str(row.get("symbol") or ""),
        "name": str(row.get("name") or row.get("symbol") or ""),
        "price": row.get("price"),
        "change": row.get("change"),
        "change_pct": row.get("change_percent")
        if row.get("change_percent") is not None
        else row.get("changesPercentage"),
        "currency": row.get("currency"),
        "volume": row.get("volume"),
        "freshness": row.get("freshness"),
        "as_of": row.get("as_of"),
    }


def _compact_financial_row(row: dict[str, Any]) -> dict[str, Any]:
    drop_keys = {"link", "finalLink", "cik", "acceptedDate", "fillingDate"}
    return {
        k: v
        for k, v in row.items()
        if k not in drop_keys and v is not None
    }


async def _fetch_market_data_impl(
    *,
    user_id: str,
    action: Literal["quote", "daily_bars", "market_overview"],
    symbols: list[str] | None,
    period: str,
    limit: int,
) -> dict[str, Any]:
    from src.tools.market_data.implementations import (
        fetch_daily_prices,
        fetch_market_overview,
        fetch_quote,
    )

    cfg = {"configurable": {"user_id": user_id}}
    clean_symbols = [
        str(s).strip() for s in (symbols or []) if isinstance(s, str) and s.strip()
    ][:20]

    if action == "quote":
        if not clean_symbols:
            raise McpToolError("invalid_argument", "action='quote' 必须提供至少一个 symbol。")
        content, artifact = await fetch_quote(clean_symbols, config=cfg)
        raw_quotes = artifact.get("quotes") if isinstance(artifact, dict) else []
        quotes = [
            _compact_quote_row(q) for q in (raw_quotes or []) if isinstance(q, dict)
        ]
        return {
            "action": "quote",
            "quotes": quotes,
            "as_of": artifact.get("as_of") if isinstance(artifact, dict) else None,
            "all_realtime": bool(artifact.get("all_realtime", False))
            if isinstance(artifact, dict)
            else False,
            "summary": content[:2000] if not quotes else None,
        }

    if action == "daily_bars":
        if not clean_symbols:
            raise McpToolError("invalid_argument", "action='daily_bars' 必须提供 symbol。")
        symbol = clean_symbols[0]
        period_key = str(period or "6m").strip().lower()
        start_date: str | None = None
        capped_limit = max(1, min(int(limit), MAX_DAILY_BARS_LIMIT))
        if period_key == "ytd":
            start_date = date(date.today().year, 1, 1).isoformat()
        elif period_key in _PERIOD_TO_TRADING_DAYS:
            capped_limit = min(capped_limit, _PERIOD_TO_TRADING_DAYS[period_key])

        content, artifact = await fetch_daily_prices(
            symbol,
            start_date=start_date,
            end_date=None,
            limit=capped_limit if start_date is None else None,
            config=cfg,
        )
        raw_ohlcv = artifact.get("ohlcv") if isinstance(artifact, dict) else None
        rows: list[list[Any]] = []
        if isinstance(raw_ohlcv, list):
            for bar in raw_ohlcv[-capped_limit:]:
                if isinstance(bar, dict):
                    rows.append(
                        [
                            bar.get("date"),
                            bar.get("open"),
                            bar.get("high"),
                            bar.get("low"),
                            bar.get("close"),
                            bar.get("volume"),
                        ]
                    )
        return {
            "action": "daily_bars",
            "symbol": str(artifact.get("symbol") or symbol)
            if isinstance(artifact, dict)
            else symbol,
            "period": period_key,
            "columns": ["date", "open", "high", "low", "close", "volume"],
            "rows": rows,
            "count": len(rows),
            "summary": content[:2000] if not rows else None,
        }

    if action == "market_overview":
        region = "us"
        indices: list[str] | None = None
        if clean_symbols:
            if len(clean_symbols) == 1 and clean_symbols[0].lower() in _MARKET_OVERVIEW_REGIONS:
                region = clean_symbols[0].lower()
            else:
                indices = clean_symbols
        content, artifact = await fetch_market_overview(
            region=region,
            indices=indices,
            config=cfg,
        )
        return {
            "action": "market_overview",
            "region": artifact.get("region", region) if isinstance(artifact, dict) else region,
            "date": artifact.get("date") if isinstance(artifact, dict) else None,
            "indices": artifact.get("indices") if isinstance(artifact, dict) else None,
            "sectors": artifact.get("sectors") if isinstance(artifact, dict) else None,
            "summary": content[:4000],
        }

    raise McpToolError(
        "invalid_argument",
        "action 仅支持 quote、daily_bars 或 market_overview。",
    )


async def _fetch_financials_impl(
    *,
    symbol: str,
    statement: Literal["overview", "income", "balance", "cashflow", "ratios", "segments"],
    period: Literal["annual", "quarter"],
    limit: int,
) -> dict[str, Any]:
    from src.data_client.registry import get_financial_data_provider
    from src.tools.market_data.implementations import fetch_company_overview_data

    clean_symbol = str(symbol or "").strip().upper()
    if not clean_symbol:
        raise McpToolError("invalid_argument", "symbol 不能为空。")
    safe_limit = max(1, min(int(limit), MAX_FINANCIAL_PERIODS))

    if statement == "overview":
        overview = await fetch_company_overview_data(clean_symbol)
        currency = None
        if isinstance(overview, dict):
            profile = overview.get("profile")
            if isinstance(profile, dict):
                currency = profile.get("currency")
            if not currency and isinstance(overview.get("quote"), dict):
                currency = overview["quote"].get("currency")
        return {
            "symbol": clean_symbol,
            "statement": "overview",
            "currency": currency,
            "period": period,
            "rows": [overview] if isinstance(overview, dict) else [],
        }

    provider = await get_financial_data_provider()
    financial = provider.financial
    if financial is None:
        raise McpToolError(
            "service_unavailable",
            "财务数据源当前未配置。",
            retryable=False,
        )

    raw_rows: list[dict[str, Any]] = []
    if statement == "income":
        raw_rows = list(
            await financial.get_income_statements(
                clean_symbol, period=period, limit=safe_limit
            )
            or []
        )
    elif statement == "cashflow":
        raw_rows = list(
            await financial.get_cash_flows(
                clean_symbol, period=period, limit=safe_limit
            )
            or []
        )
    elif statement == "ratios":
        ratios, metrics = await asyncio.gather(
            financial.get_financial_ratios(clean_symbol),
            financial.get_key_metrics(clean_symbol),
            return_exceptions=True,
        )
        merged: dict[str, Any] = {}
        if isinstance(ratios, list) and ratios and isinstance(ratios[0], dict):
            merged["ratios_ttm"] = _compact_financial_row(ratios[0])
        if isinstance(metrics, list) and metrics and isinstance(metrics[0], dict):
            merged["key_metrics_ttm"] = _compact_financial_row(metrics[0])
        raw_rows = [merged] if merged else []
    elif statement == "segments":
        raw_rows = list(
            await financial.get_revenue_by_segment(
                clean_symbol, segment_type="product"
            )
            or []
        )
    elif statement == "balance":
        get_bs = getattr(financial, "get_balance_sheets", None)
        if callable(get_bs):
            raw_rows = list(
                await get_bs(clean_symbol, period=period, limit=safe_limit) or []
            )
        else:
            try:
                from src.data_client.fmp import get_fmp_client

                fmp = await get_fmp_client()
                raw_rows = list(
                    await fmp.get_balance_sheet(
                        clean_symbol, period=period, limit=safe_limit
                    )
                    or []
                )
            except Exception as exc:
                logger.warning(
                    "Balance sheet fetch failed for symbol=%s: %s",
                    clean_symbol,
                    type(exc).__name__,
                )
                raw_rows = []
    else:
        raise McpToolError(
            "invalid_argument",
            "statement 仅支持 overview、income、balance、cashflow、ratios 或 segments。",
        )

    compact_rows = [
        _compact_financial_row(r) if isinstance(r, dict) else {"value": r}
        for r in raw_rows[:safe_limit]
    ]
    currency = None
    for row in compact_rows:
        if isinstance(row, dict) and row.get("reportedCurrency"):
            currency = row["reportedCurrency"]
            break
    return {
        "symbol": clean_symbol,
        "statement": statement,
        "currency": currency,
        "period": period,
        "rows": compact_rows,
    }


async def _fetch_sec_filings_impl(
    *,
    action: Literal["list", "read_section", "xbrl_facts"],
    symbol: str,
    form_types: list[str] | None,
    accession_no: str | None,
    section: str | None,
    concept: str | None,
    offset_chars: int,
    max_chars: int,
) -> dict[str, Any]:
    from src.tools.sec import edgar

    clean_symbol = str(symbol or "").strip().upper()
    if not clean_symbol:
        raise McpToolError("invalid_argument", "symbol 不能为空。")

    forms = [
        str(f).strip().upper()
        for f in (form_types or list(DEFAULT_SEC_FORM_TYPES))
        if isinstance(f, str) and f.strip()
    ] or list(DEFAULT_SEC_FORM_TYPES)

    if action == "list":
        try:
            co = await edgar.company(clean_symbol)
        except edgar.NotAFiler as exc:
            raise McpToolError(
                "not_found", f"未在 SEC EDGAR 中找到标的 {clean_symbol}。"
            ) from exc

        allowed = set(forms)
        matched = [
            r
            for r in (co.filings or [])
            if isinstance(r, dict) and str(r.get("form") or "").upper() in allowed
        ]
        matched.sort(key=lambda r: str(r.get("filing_date") or ""), reverse=True)
        filings = []
        for r in matched[:30]:
            acc = str(r.get("accession_number") or r.get("accessionNumber") or "")
            if not acc:
                continue
            filings.append(
                {
                    "form": str(r.get("form") or ""),
                    "filing_date": str(r.get("filing_date") or ""),
                    "report_date": str(r.get("report_date") or "") or None,
                    "accession_no": acc,
                    "edgar_url": edgar.index_url(co.cik, acc),
                }
            )
        return {
            "action": "list",
            "symbol": co.symbol,
            "name": co.name,
            "cik": str(co.cik).zfill(10),
            "filings": filings,
        }

    if action == "read_section":
        from edgar_engine.filings import FilingRef
        from src.tools.sec import render as sec_render

        try:
            co = await edgar.company(clean_symbol)
        except edgar.NotAFiler as exc:
            raise McpToolError(
                "not_found", f"未在 SEC EDGAR 中找到标的 {clean_symbol}。"
            ) from exc

        target_row: dict[str, Any] | None = None
        clean_acc = str(accession_no or "").strip()
        if clean_acc:
            for r in co.filings or []:
                acc = str(r.get("accession_number") or r.get("accessionNumber") or "")
                if acc == clean_acc:
                    target_row = r
                    break
            if target_row is None:
                raise McpToolError(
                    "not_found", f"未找到申报编号为 {clean_acc} 的 SEC 文件。"
                )
        else:
            allowed = set(forms)
            candidates = [
                r
                for r in (co.filings or [])
                if isinstance(r, dict) and str(r.get("form") or "").upper() in allowed
            ]
            candidates.sort(key=lambda r: str(r.get("filing_date") or ""), reverse=True)
            if not candidates:
                raise McpToolError(
                    "not_found", f"未找到 {clean_symbol} 的 {', '.join(forms)} 申报文件。"
                )
            target_row = candidates[0]

        acc = str(target_row.get("accession_number") or target_row.get("accessionNumber") or "")
        form = str(target_row.get("form") or forms[0])
        filing_date = str(target_row.get("filing_date") or "")
        report_date = str(target_row.get("report_date") or "") or None
        ref = FilingRef(co.cik, acc, form, filing_date, report_date=report_date)

        try:
            fs = await edgar.sections(co, ref)
        except edgar.UnreadableFiling as exc:
            raise McpToolError(
                "upstream_error",
                f"无法解析该 SEC 申报文件原文，请直接查阅 EDGAR：{exc.url}",
                retryable=False,
            ) from exc

        available: list[dict[str, str]] = []
        chosen_body = ""
        needle = str(section or "").strip().lower()
        all_bodies: list[str] = []
        for item_obj in fs.items.values():
            code = str(item_obj.item)
            title = str(sec_render.title(fs, item_obj))
            available.append({"item": code, "title": title})
            body = str(sec_render.item_body(fs, item_obj) or "")
            if needle:
                if (
                    code.lower() == needle
                    or title.lower() == needle
                    or needle in code.lower()
                    or needle in title.lower()
                ) and not chosen_body:
                    chosen_body = body
            else:
                all_bodies.append(f"## {code} {title}\n\n{body}")

        if needle and not chosen_body:
            raise McpToolError(
                "not_found",
                f"未找到章节「{section}」，可选章节：{[a['item'] for a in available[:15]]}。",
            )
        selected_text = chosen_body if needle else "\n\n".join(all_bodies)
        sliced = slice_text(selected_text, offset_chars=offset_chars, max_chars=max_chars)
        return {
            "action": "read_section",
            "symbol": co.symbol,
            "cik": str(co.cik).zfill(10),
            "form": form,
            "accession_no": acc,
            "filing_date": filing_date,
            "section": section,
            "available_sections": available if offset_chars == 0 else [],
            "content_slice": sliced["slice"],
            "offset_chars": sliced["offset_chars"],
            "next_offset_chars": sliced["next_offset_chars"],
            "truncated": sliced["truncated"],
            "edgar_url": edgar.index_url(co.cik, acc),
        }

    if action == "xbrl_facts":
        from plugins.dalton_sec import dalton_sec_mcp_server as sec_mod

        concepts_arg: list[str] = (
            [c.strip() for c in str(concept).split(",") if c.strip()]
            if concept and str(concept).strip()
            else ["revenue", "net_income", "eps_diluted"]
        )

        deadline = time.monotonic() + _BLOCKING_IO_TIMEOUT_SECONDS

        def _remaining_budget() -> float:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("SEC XBRL request exceeded remaining timeout budget")
            return rem

        def _load_facts() -> dict[str, Any]:
            cik10, _ = sec_mod.resolve_cik(clean_symbol, timeout=_remaining_budget())
            facts_json = sec_mod.fetch_company_facts(cik10, timeout=_remaining_budget())
            sub_json: dict[str, Any] | None = None
            rem_sub = deadline - time.monotonic()
            if rem_sub > 0:
                try:
                    sub_json = sec_mod.fetch_submissions(cik10, timeout=rem_sub)
                except Exception:
                    sub_json = None
            normalized = sec_mod.normalize_company_facts(
                facts_json=facts_json,
                ticker=clean_symbol,
                concepts=concepts_arg,
                period="trailing:8q",
                submissions_json=sub_json,
            )
            return {
                "action": "xbrl_facts",
                "symbol": clean_symbol,
                "cik": cik10,
                "period": "trailing:8q",
                "concepts": normalized.get("concepts") or {},
            }

        try:
            return await _run_blocking(_load_facts)
        except ValueError as exc:
            raise McpToolError("not_found", str(exc)) from exc
        except Exception as exc:
            if _is_timeout_exception(exc):
                raise McpToolError(
                    "timeout",
                    "SEC XBRL 数据查询超时，请稍后重试。",
                    retryable=True,
                    retry_after_s=5,
                    audit_status="timeout",
                ) from exc
            if isinstance(exc, (http.client.HTTPException, urllib.error.URLError)):
                raise McpToolError(
                    "upstream_error",
                    "SEC EDGAR 上游响应不完整或连接异常，请稍后重试。",
                    retryable=True,
                    retry_after_s=5,
                ) from exc
            raise

    raise McpToolError(
        "invalid_argument",
        "action 仅支持 list、read_section 或 xbrl_facts。",
    )


async def _fetch_macro_data_impl(
    *,
    action: Literal["series", "yield_curve", "catalog"],
    series_id: str | None,
    start_date: str | None,
    limit: int,
) -> dict[str, Any]:
    from plugins.dalton_macro import dalton_macro_mcp_server as macro_mod

    safe_limit = max(1, min(int(limit), MAX_MACRO_LIMIT))
    today_iso = date.today().isoformat()

    if action == "catalog":
        return {
            "action": "catalog",
            "series": dict(macro_mod.CATALOG),
            "count": len(macro_mod.CATALOG),
        }

    if action == "series":
        clean_series = str(series_id or "").strip()
        if not clean_series:
            raise McpToolError("invalid_argument", "action='series' 必须提供 series_id。")
        eff_start = (
            str(start_date).strip()
            if start_date and str(start_date).strip()
            else (date.today() - timedelta(days=365)).isoformat()
        )
        deadline = time.monotonic() + _BLOCKING_IO_TIMEOUT_SECONDS
        try:
            if clean_series.lower() in macro_mod.TREASURY_DATASETS:
                res = await _run_blocking(
                    macro_mod.fetch_treasury_data,
                    dataset=clean_series.lower(),
                    start=eff_start,
                    end=today_iso,
                    limit=safe_limit,
                    deadline=deadline,
                )
            else:
                def _load_fred() -> dict[str, Any]:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise TimeoutError("FRED request exceeded timeout budget")
                    return macro_mod.fetch_fred_series(
                        series=clean_series.upper(),
                        start=eff_start,
                        end=today_iso,
                        limit=safe_limit,
                        timeout=rem,
                    )

                res = await _run_blocking(_load_fred)
        except ValueError as exc:
            raise McpToolError("invalid_argument", str(exc)) from exc
        except Exception as exc:
            if _is_timeout_exception(exc):
                raise McpToolError(
                    "timeout",
                    "宏观数据查询超时，请缩小日期范围或稍后重试。",
                    retryable=True,
                    retry_after_s=5,
                    audit_status="timeout",
                ) from exc
            raise

        return {
            "action": "series",
            "series_id": clean_series.upper(),
            "source": res.get("source"),
            "start_date": res.get("start"),
            "end_date": res.get("end"),
            "count": res.get("count", 0),
            "rows": res.get("rows") or [],
        }

    if action == "yield_curve":
        eff_start = (
            str(start_date).strip()
            if start_date and str(start_date).strip()
            else (date.today() - timedelta(days=30)).isoformat()
        )

        deadline = time.monotonic() + _BLOCKING_IO_TIMEOUT_SECONDS

        async def _one_tenor(sid: str, label: str) -> dict[str, Any] | None:
            def _load_tenor() -> dict[str, Any]:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("Yield curve request exceeded timeout budget")
                return macro_mod.fetch_fred_series(
                    series=sid,
                    start=eff_start,
                    end=today_iso,
                    limit=5,
                    timeout=rem,
                )

            res = await _run_blocking(_load_tenor)
            valid = [
                r
                for r in (res.get("rows") or [])
                if r.get("value") is not None and str(r.get("value")).strip() != ""
            ]
            if not valid:
                return None
            latest = valid[-1]
            return {
                "series_id": sid,
                "maturity": label,
                "value": latest.get("value"),
                "observation_date": latest.get("observation_date"),
            }

        results = await asyncio.gather(
            *(_one_tenor(sid, label) for sid, label in _YIELD_CURVE_SERIES),
            return_exceptions=True,
        )
        maturities: list[dict[str, Any]] = []
        failed_maturities: list[str] = []
        as_of: str | None = None
        for (_sid, label), item in zip(_YIELD_CURVE_SERIES, results):
            if isinstance(item, dict) and item.get("value") is not None:
                maturities.append(item)
                obs = item.get("observation_date")
                if isinstance(obs, str) and (as_of is None or obs > as_of):
                    as_of = obs
            else:
                failed_maturities.append(label)
        if not maturities:
            raise McpToolError(
                "timeout",
                "美债收益率曲线查询超时或暂无有效报价，请稍后重试。",
                retryable=True,
                retry_after_s=5,
                audit_status="timeout",
            )
        out: dict[str, Any] = {
            "action": "yield_curve",
            "as_of": as_of,
            "maturities": maturities,
        }
        if failed_maturities:
            out["failed_maturities"] = failed_maturities
            out["truncated"] = True
        return out

    raise McpToolError(
        "invalid_argument",
        "action 仅支持 series、yield_curve 或 catalog。",
    )


# ---------------------------------------------------------------------------
# Tool Registration (8 Core Tools + Optional Extra Plugins)
# ---------------------------------------------------------------------------


def register_data_tools(
    server: MCPServer,
    *,
    research_client: ResearchHostClient | None = None,
    load_plugins: bool = True,
) -> None:
    """Register the 8 core data-layer tools on ``server`` and load optional gateway plugins."""

    # 1. research_search
    @server.tool(
        name="research_search",
        description="跨研究库或指定研究源检索文档与摘要（返回标准化 doc_id、标题、日期与摘要，慢源超时时自动降级为部分成功）。",
        annotations=_READ_ONLY_DATA_ANNOTATIONS,
    )
    async def research_search(
        query: str,
        source: str = "all",
        ticker: str | None = None,
        date_from: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        clean_query = str(query or "").strip()
        clean_source = str(source or "all").strip().lower() or "all"
        clean_ticker = str(ticker).strip().upper() if ticker else None
        clean_date = str(date_from).strip() if date_from else None
        safe_limit = max(1, min(int(limit), MAX_RESEARCH_SEARCH_LIMIT))

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            return await _run_federated_search(
                client=_resolve_client(research_client),
                user_id=principal.user_id,
                query=clean_query,
                source=clean_source,
                ticker=clean_ticker,
                date_from=clean_date,
                limit=safe_limit,
            )

        return await run_tool(
            "research_search",
            scope="data:read",
            kind="data",
            args_summary={
                "query": clean_query,
                "source": clean_source,
                "ticker": clean_ticker,
                "date_from": clean_date,
                "limit": safe_limit,
            },
            upstream_sources=[clean_source],
            fn=_impl,
        )

    # 2. research_read
    @server.tool(
        name="research_read",
        description="按 doc_id 分段读取研究库文档正文（支持 offset_chars / max_chars 续读）。",
        annotations=_READ_ONLY_DATA_ANNOTATIONS,
    )
    async def research_read(
        doc_id: str,
        offset_chars: int = 0,
        max_chars: int = DEFAULT_SLICE_CHARS,
    ) -> dict[str, Any]:
        clean_doc_id = str(doc_id or "").strip()
        prefix = clean_doc_id.split(":", 1)[0].strip().lower() if ":" in clean_doc_id else ""

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            return await _run_federated_read(
                client=_resolve_client(research_client),
                user_id=principal.user_id,
                doc_id=clean_doc_id,
                offset_chars=offset_chars,
                max_chars=max_chars,
            )

        return await run_tool(
            "research_read",
            scope="data:read",
            kind="paid",
            args_summary={
                "doc_id": clean_doc_id,
                "offset_chars": offset_chars,
                "max_chars": max_chars,
            },
            upstream_sources=[prefix] if prefix else None,
            fn=_impl,
        )

    # 3. get_market_data
    @server.tool(
        name="get_market_data",
        description="查询实时报价快照（quote）、历史日线 OHLCV（daily_bars，最多 252 根）或大盘与板块概览（market_overview）。",
        annotations=_READ_ONLY_DATA_ANNOTATIONS,
    )
    async def get_market_data(
        action: Literal["quote", "daily_bars", "market_overview"],
        symbols: list[str] | None = None,
        period: str = "6m",
        limit: int = 120,
    ) -> dict[str, Any]:
        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            return await _fetch_market_data_impl(
                user_id=principal.user_id,
                action=action,
                symbols=symbols,
                period=period,
                limit=limit,
            )

        return await run_tool(
            "get_market_data",
            scope="data:read",
            kind="data",
            args_summary={
                "action": action,
                "symbols": list(symbols or [])[:10],
                "period": period,
                "limit": limit,
            },
            upstream_sources=["market_data"],
            fn=_impl,
        )

    # 4. get_financials
    @server.tool(
        name="get_financials",
        description="查询公司财务概览与结构化报表（overview、income、balance、cashflow、ratios、segments）。",
        annotations=_READ_ONLY_DATA_ANNOTATIONS,
    )
    async def get_financials(
        symbol: str,
        statement: Literal[
            "overview", "income", "balance", "cashflow", "ratios", "segments"
        ] = "overview",
        period: Literal["annual", "quarter"] = "quarter",
        limit: int = 8,
    ) -> dict[str, Any]:
        clean_symbol = str(symbol or "").strip().upper()

        async def _impl() -> dict[str, Any]:
            return await _fetch_financials_impl(
                symbol=clean_symbol,
                statement=statement,
                period=period,
                limit=limit,
            )

        return await run_tool(
            "get_financials",
            scope="data:read",
            kind="data",
            args_summary={
                "symbol": clean_symbol,
                "statement": statement,
                "period": period,
                "limit": limit,
            },
            upstream_sources=["financials"],
            fn=_impl,
        )

    # 5. sec_filings
    @server.tool(
        name="sec_filings",
        description="查询美股 SEC EDGAR 申报列表（list）、按章节分段读取申报原文（read_section）或拉取标准化 XBRL 财务序列（xbrl_facts）。",
        annotations=_READ_ONLY_DATA_ANNOTATIONS,
    )
    async def sec_filings(
        action: Literal["list", "read_section", "xbrl_facts"],
        symbol: str,
        form_types: list[str] | None = None,
        accession_no: str | None = None,
        section: str | None = None,
        concept: str | None = None,
        offset_chars: int = 0,
        max_chars: int = DEFAULT_SLICE_CHARS,
    ) -> dict[str, Any]:
        clean_symbol = str(symbol or "").strip().upper()

        async def _impl() -> dict[str, Any]:
            return await _fetch_sec_filings_impl(
                action=action,
                symbol=clean_symbol,
                form_types=form_types,
                accession_no=accession_no,
                section=section,
                concept=concept,
                offset_chars=offset_chars,
                max_chars=max_chars,
            )

        return await run_tool(
            "sec_filings",
            scope="data:read",
            kind="data",
            args_summary={
                "action": action,
                "symbol": clean_symbol,
                "form_types": list(form_types or DEFAULT_SEC_FORM_TYPES)[:5],
                "accession_no": accession_no,
                "section": section,
                "concept": concept,
            },
            upstream_sources=["sec_edgar"],
            fn=_impl,
        )

    # 6. get_macro_data
    @server.tool(
        name="get_macro_data",
        description="查询官方宏观经济序列（series，支持 FRED 指标与美国财政部 tga/debt）、美债收益率曲线（yield_curve）或常用指标目录（catalog）。",
        annotations=_READ_ONLY_DATA_ANNOTATIONS,
    )
    async def get_macro_data(
        action: Literal["series", "yield_curve", "catalog"],
        series_id: str | None = None,
        start_date: str | None = None,
        limit: int = 60,
    ) -> dict[str, Any]:
        async def _impl() -> dict[str, Any]:
            return await _fetch_macro_data_impl(
                action=action,
                series_id=series_id,
                start_date=start_date,
                limit=limit,
            )

        return await run_tool(
            "get_macro_data",
            scope="data:read",
            kind="data",
            args_summary={
                "action": action,
                "series_id": series_id,
                "start_date": start_date,
                "limit": limit,
            },
            upstream_sources=["macro"],
            fn=_impl,
        )

    # 7. search (Standard MCP search tool)
    @server.tool(
        name="search",
        description="并行检索当前用户可见的报告、结论卡、监控面板与研究库文档，返回标准 {results: [{id, title, url}]} 列表供 fetch 读取。",
        annotations=_READ_ONLY_DATA_ANNOTATIONS,
    )
    async def search(query: str) -> dict[str, Any]:
        clean_query = str(query or "").strip()

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            if not clean_query:
                raise McpToolError("invalid_argument", "query 不能为空。")

            reports_task = list_visible_reports_and_cards(
                user_id=principal.user_id,
                kind="all",
                query=clean_query,
                limit=10,
                offset=0,
            )
            library_task = _run_federated_search(
                client=_resolve_client(research_client),
                user_id=principal.user_id,
                query=clean_query,
                source="all",
                limit=8,
                include_top_level_blocks=False,
                media="text",
            )
            reports_res, library_res = await asyncio.gather(
                reports_task, library_task, return_exceptions=True
            )

            results: list[dict[str, str]] = []
            seen_ids: set[str] = set()

            if isinstance(reports_res, dict):
                for item in reports_res.get("items") or []:
                    if not isinstance(item, dict):
                        continue
                    item_id = str(item.get("item_id") or "").strip()
                    if not item_id or item_id in seen_ids:
                        continue
                    seen_ids.add(item_id)
                    results.append(
                        {
                            "id": item_id,
                            "title": str(item.get("title") or item_id),
                            "url": str(item.get("dalton_url") or _dalton_url("/chat")),
                        }
                    )
            elif isinstance(reports_res, Exception):
                logger.warning(
                    "MCP search visible reports branch failed for user_id=%s: %s",
                    principal.user_id,
                    type(reports_res).__name__,
                )

            if isinstance(library_res, dict):
                for hit in library_res.get("hits") or []:
                    if not isinstance(hit, dict):
                        continue
                    doc_id = str(hit.get("doc_id") or "").strip()
                    if not doc_id or not _is_fetchable_library_doc_id(doc_id):
                        continue
                    result_id = f"lib:{doc_id}"
                    if result_id in seen_ids:
                        continue
                    seen_ids.add(result_id)
                    hit_url = str(hit.get("url") or "").strip() or _dalton_url(
                        f"/library?doc={quote(doc_id, safe='')}"
                    )
                    results.append(
                        {
                            "id": result_id,
                            "title": str(hit.get("title") or doc_id),
                            "url": hit_url,
                        }
                    )
            elif isinstance(library_res, Exception):
                logger.warning(
                    "MCP search research library branch failed for user_id=%s: %s",
                    principal.user_id,
                    type(library_res).__name__,
                )

            return {"results": results}

        return await run_tool(
            "search",
            scope="data:read agent:read",
            kind="data",
            args_summary={"query": clean_query},
            upstream_sources=["reports", "federated"],
            fn=_impl,
        )

    # 8. fetch (Standard MCP fetch tool)
    @server.tool(
        name="fetch",
        description="按 search 返回的 id 前缀读取完整内容（支持 pub:、verdict:、mon:、doc:、ws: 与 lib:），返回标准 {id, title, text, url, metadata} 结构。",
        annotations=_READ_ONLY_DATA_ANNOTATIONS,
    )
    async def fetch(id: str) -> dict[str, Any]:
        clean_id = str(id or "").strip()
        prefix = clean_id.split(":", 1)[0].strip().lower() if ":" in clean_id else ""
        is_library = prefix == "lib"
        tool_kind: Literal["data", "paid"] = "paid" if is_library else "data"
        required_scope = "data:read agent:read"
        lib_source = ""
        if is_library:
            inner_doc = clean_id[4:].strip()
            if ":" in inner_doc:
                lib_source = inner_doc.split(":", 1)[0].strip().lower()

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            if not clean_id or ":" not in clean_id:
                raise McpToolError(
                    "invalid_argument",
                    "id 格式无效，应以 pub:、verdict:、mon:、doc:、ws: 或 lib: 开头。",
                )

            if prefix in ("pub", "verdict", "mon", "doc"):
                item = await read_visible_report_or_card(
                    user_id=principal.user_id,
                    item_id=clean_id,
                    offset_chars=0,
                    max_chars=MAX_SLICE_CHARS,
                )
                return {
                    "id": clean_id,
                    "title": str(item.get("title") or clean_id),
                    "text": str(item.get("content_slice") or ""),
                    "url": str(item.get("dalton_url") or _dalton_url("/chat")),
                    "metadata": {
                        "ticker": item.get("ticker"),
                        "summary": item.get("summary"),
                        "truncated": bool(item.get("truncated", False)),
                        "total_chars": item.get("total_chars"),
                    },
                }

            if prefix == "ws":
                rest = clean_id[3:]
                if ":" not in rest:
                    raise McpToolError(
                        "invalid_argument",
                        "工作区文件 id 格式应为 ws:<workspace_id>:<path>。",
                    )
                ws_id, rel_path = rest.split(":", 1)
                item = await read_visible_workspace_file(
                    user_id=principal.user_id,
                    workspace_id=ws_id,
                    path=rel_path,
                    offset_chars=0,
                    max_chars=MAX_SLICE_CHARS,
                )
                return {
                    "id": clean_id,
                    "title": str(item.get("path") or rel_path),
                    "text": str(item.get("content") or ""),
                    "url": str(item.get("dalton_url") or _dalton_url("/chat")),
                    "metadata": {
                        "workspace_id": item.get("workspace_id"),
                        "path": item.get("path"),
                        "truncated": bool(item.get("truncated", False)),
                        "total_chars": item.get("total_chars"),
                    },
                }

            if prefix == "lib":
                doc_id = clean_id[4:].strip()
                item = await _run_federated_read(
                    client=_resolve_client(research_client),
                    user_id=principal.user_id,
                    doc_id=doc_id,
                    offset_chars=0,
                    max_chars=MAX_SLICE_CHARS,
                )
                raw_meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
                doc_url = str(raw_meta.get("url") or "").strip() or _dalton_url(
                    f"/library?doc={quote(doc_id, safe='')}"
                )
                return {
                    "id": clean_id,
                    "title": str(item.get("title") or doc_id),
                    "text": str(item.get("content_slice") or ""),
                    "url": doc_url,
                    "metadata": {
                        "source": item.get("source"),
                        "date": item.get("date"),
                        "truncated": bool(item.get("truncated", False)),
                        **raw_meta,
                    },
                }

            raise McpToolError(
                "invalid_argument",
                "id 前缀不受支持，请使用 pub:、verdict:、mon:、doc:、ws: 或 lib:。",
            )

        return await run_tool(
            "fetch",
            scope=required_scope,
            kind=tool_kind,
            args_summary={"id": clean_id},
            upstream_sources=[lib_source] if lib_source else ([prefix] if prefix else None),
            fn=_impl,
        )

    if load_plugins:
        load_mcp_gateway_plugins(server, client=research_client)


__all__ = [
    "MAX_DAILY_BARS_LIMIT",
    "MAX_RESEARCH_SEARCH_LIMIT",
    "register_data_tools",
]
