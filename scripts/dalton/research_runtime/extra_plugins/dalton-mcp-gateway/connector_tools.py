"""Everflow extra plugin tools for the Dalton MCP gateway.

Loaded dynamically from ``DALTON_EXTRA_PLUGINS_DIR`` when declared under
``extensions["ai.dalton"]["mcp_gateway"]`` in ``plugin.json``. Excluded from
Standalone Core releases.

Registers up to 3 read-only commercial connector tools via ``guards.run_tool``:
- ``transcript_lookup`` (``/mcp/alphaengine``; ``kind="paid"`` on full-text ``get``)
- ``get_consensus_estimates`` (``/mcp/estimates``; ``kind="data"``)
- ``cnhk_filings`` (``/mcp/cnhk``; ``kind="data"``)
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib
import math
import re
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from src.dalton.capabilities import CapabilityId, has_capability
from src.dalton.mcp_gateway.guards import (
    DEFAULT_SLICE_CHARS,
    MAX_SLICE_CHARS,
    McpToolError,
    run_tool,
    slice_text,
)
from src.dalton.mcp_gateway.research_client import (
    ResearchHostClient,
    extract_research_document_page,
    get_research_host_client,
)
from src.dalton.mcp_gateway.server import current_mcp_principal

_READ_ONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)

_HK_DOT_RE = re.compile(r"^0*(\d{1,5})\.HK$", re.IGNORECASE)
_CN_DOT_RE = re.compile(r"^(\d{6})\.(SH|SZ|SS)$", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CN_TZ = timezone(timedelta(hours=8))


def _cnhk_today() -> date:
    return datetime.now(_CN_TZ).date()


def _extract_cnhk_date_cn(item: dict[str, Any]) -> str:
    raw_ts = item.get("announcementTime")
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
        ts_val = float(raw_ts)
    elif isinstance(raw_ts, str) and raw_ts.strip().isdigit():
        ts_val = float(raw_ts.strip())
    else:
        ts_val = 0.0
    if math.isfinite(ts_val) and ts_val > 0:
        if ts_val >= 1e11:
            ts_val /= 1000.0
        return datetime.fromtimestamp(ts_val, tz=_CN_TZ).date().isoformat()

    raw_date = str(
        item.get("date") or item.get("publish_time") or item.get("published_at") or ""
    ).strip()
    if not raw_date:
        return ""
    if _ISO_DATE_RE.fullmatch(raw_date):
        return raw_date
    try:
        parsed = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if parsed.tzinfo is not None:
        return parsed.astimezone(_CN_TZ).date().isoformat()
    return parsed.date().isoformat()


def _is_cnhk_partial_or_page_error(payload: dict[str, Any]) -> bool:
    containers: list[dict[str, Any]] = [payload]
    inner = payload.get("data")
    if isinstance(inner, dict):
        containers.append(inner)
    for obj in containers:
        if str(obj.get("status") or "").strip().lower() == "partial":
            return True
        page_err = obj.get("page_error")
        if isinstance(page_err, str):
            if page_err.strip():
                return True
        elif page_err:
            return True
        page_errs = obj.get("page_errors")
        if isinstance(page_errs, list) and page_errs:
            return True
    return False


def _is_valid_cnhk_code(code: str) -> bool:
    return bool(code) and code.isdigit() and len(code) in (5, 6)


def _cnhk_filing_digest(
    filing_date: str,
    title: str,
    pdf_link: str,
    announcement_id: str = "",
) -> str | None:
    if pdf_link:
        raw = f"pdf:{pdf_link}"
    elif announcement_id:
        # Same-day filings with the same title and no PDF would otherwise share an id.
        raw = f"id:{announcement_id}"
    elif title:
        raw = f"{filing_date}|{title}"
    else:
        return None
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _build_cnhk_doc_id(
    ticker: str, item: dict[str, Any], *, legacy: bool = False
) -> str | None:
    """``legacy=True`` ignores ``announcement_id`` so ids saved before it existed still resolve."""
    existing = str(item.get("doc_id") or "").strip()
    if existing.lower().startswith("cnhk:"):
        parts = existing.split(":")
        if len(parts) == 4 and all(p.strip() for p in parts):
            return existing
    clean_ticker = str(ticker or item.get("ticker") or "").strip()
    if not clean_ticker:
        return None
    filing_date = _extract_cnhk_date_cn(item)
    date_part = filing_date if _ISO_DATE_RE.fullmatch(filing_date) else "undated"
    title = str(item.get("title") or item.get("name") or "").strip()
    pdf_link = str(item.get("pdf_link") or item.get("url") or "").strip()
    announcement_id = "" if legacy else str(item.get("announcement_id") or "").strip()
    digest = _cnhk_filing_digest(filing_date, title, pdf_link, announcement_id)
    if not digest:
        return None
    return f"cnhk:{clean_ticker}:{date_part}:{digest}"


def _extract_cnhk_raw_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    inner = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    raw_items = (
        inner.get("filings")
        or inner.get("items")
        or inner.get("results")
        or inner.get("rows")
        or payload.get("filings")
        or payload.get("rows")
        or payload.get("results")
        or []
    )
    if not isinstance(raw_items, list):
        return []
    return [it for it in raw_items if isinstance(it, dict)]


def _parse_cnhk_doc_id(
    raw_doc_id: str,
    *,
    fallback_ticker: str,
) -> tuple[str, str | None, str | None]:
    clean = str(raw_doc_id or "").strip()
    if ":" in clean:
        prefix, remainder = clean.split(":", 1)
        if prefix.strip().lower() != "cnhk" or not remainder.strip():
            raise McpToolError(
                "invalid_argument",
                "cnhk_filings 仅接受港 A 公告连接器自身的稳定文档标识（cnhk:<ticker>:<date>:<hash>）；跨研究库全文请使用 research_read。",
            )
        target_remainder = remainder.strip()
    else:
        target_remainder = clean

    parts = target_remainder.split(":")
    if len(parts) == 3:
        parsed_ticker, parsed_date, parsed_digest = (
            parts[0].strip(),
            parts[1].strip(),
            parts[2].strip(),
        )
        ticker = (
            parsed_ticker
            if parsed_ticker and parsed_ticker != "unknown"
            else fallback_ticker
        )
        iso_date = parsed_date if _ISO_DATE_RE.fullmatch(parsed_date) else None
        return ticker, iso_date, parsed_digest or None

    return fallback_ticker, None, None


def _resolve_client(override: ResearchHostClient | None) -> ResearchHostClient:
    return override if override is not None else get_research_host_client()


def _cap_enabled(
    cap: CapabilityId,
    active_caps: frozenset[CapabilityId] | None,
) -> bool:
    if active_caps is not None:
        return cap in active_caps
    return has_capability(cap)


def _normalize_cnhk_code(raw: str | None, market: Literal["HK", "CN"]) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    m_hk = _HK_DOT_RE.fullmatch(text)
    if m_hk:
        return m_hk.group(1).zfill(5)
    m_cn = _CN_DOT_RE.fullmatch(text)
    if m_cn:
        return m_cn.group(1)
    if text.isdigit():
        if market == "HK" and len(text) <= 5:
            return text.zfill(5)
        if market == "CN" and len(text) <= 6:
            return text.zfill(6)
    return text


def _raise_if_upstream_error(payload: dict[str, Any], default_msg: str) -> None:
    if payload.get("ok", True):
        return
    status = str(payload.get("status") or "").strip().lower()
    err_code = str(payload.get("error_code") or "").strip().lower()
    if err_code == "capability_disabled":
        raise McpToolError("capability_disabled", "该数据源当前未启用或不可用。", retryable=False)
    if status in ("not_found", "empty"):
        raise McpToolError("not_found", "未找到符合条件的记录。")
    if status in ("invalid_arguments", "bad_request"):
        raise McpToolError("invalid_argument", str(payload.get("error") or "请求参数无效。"))
    if status == "timeout" or err_code in ("timeout", "upstream_timeout"):
        raise McpToolError(
            "timeout",
            "上游数据源响应超时，请稍后重试。",
            retryable=True,
            retry_after_s=5,
            audit_status="timeout",
        )
    raise McpToolError(
        "upstream_error",
        str(payload.get("error") or default_msg),
        retryable=True,
        retry_after_s=5,
    )


def register_mcp_gateway_tools(
    server: MCPServer,
    *,
    client: ResearchHostClient | None = None,
    active_caps: frozenset[CapabilityId] | None = None,
) -> None:
    """Register Everflow commercial connector tools on ``server``."""

    # 1. transcript_lookup
    if _cap_enabled(CapabilityId.ALPHAENGINE, active_caps):

        @server.tool(
            name="transcript_lookup",
            description="查询业绩电话会与调研纪要列表（list）、按关键词检索纪要（search）或按 transcript_id 分段读取全文（get）。",
            annotations=_READ_ONLY_ANNOTATIONS,
        )
        async def transcript_lookup(
            action: Literal["list", "search", "get"],
            ticker: str | None = None,
            query: str | None = None,
            transcript_id: str | None = None,
            offset_chars: int = 0,
            max_chars: int = DEFAULT_SLICE_CHARS,
        ) -> dict[str, Any]:
            clean_ticker = str(ticker).strip().upper() if ticker else None
            clean_query = str(query).strip() if query else None
            clean_tid = str(transcript_id).strip() if transcript_id else None
            tool_kind: Literal["data", "paid"] = "paid" if action == "get" else "data"

            async def _impl() -> dict[str, Any]:
                principal = current_mcp_principal()
                assert principal is not None
                rh = _resolve_client(client)

                if action == "get":
                    if not clean_tid:
                        raise McpToolError(
                            "invalid_argument",
                            "action='get' 必须提供 transcript_id。",
                        )
                    raw_doc_id = (
                        clean_tid.split(":", 1)[1].strip()
                        if ":" in clean_tid
                        else clean_tid
                    )
                    safe_offset = max(0, int(offset_chars))
                    safe_max = max(1, min(int(max_chars), MAX_SLICE_CHARS))
                    payload = await rh.call_tool(
                        "alphaengine",
                        "get_document",
                        {
                            "doc_id": raw_doc_id,
                            "params": {"offset": safe_offset, "max_chars": safe_max},
                        },
                        user_id=principal.user_id,
                    )
                    _raise_if_upstream_error(payload, "读取纪要全文失败。")
                    page = extract_research_document_page(
                        payload,
                        offset_chars=safe_offset,
                        max_chars=safe_max,
                    )
                    primary = page["primary"]
                    meta = page["metadata"]
                    return {
                        "action": "get",
                        "transcript_id": clean_tid,
                        "title": str(
                            meta.get("title")
                            or meta.get("title_cn")
                            or primary.get("title")
                            or primary.get("title_cn")
                            or payload.get("title")
                            or clean_tid
                        ),
                        "publish_time": (
                            meta.get("publish_time")
                            or meta.get("date")
                            or primary.get("publish_time")
                            or primary.get("date")
                            or payload.get("date")
                        ),
                        "content_slice": page["content_slice"],
                        "offset_chars": page["offset_chars"],
                        "next_offset_chars": page["next_offset_chars"],
                        "truncated": page["truncated"],
                    }

                if action in ("list", "search"):
                    if action == "list" and not clean_ticker:
                        raise McpToolError(
                            "invalid_argument",
                            "action='list' 必须提供 ticker。",
                        )
                    if action == "search" and not clean_ticker and not clean_query:
                        raise McpToolError(
                            "invalid_argument",
                            "action='search' 必须提供 ticker 或 query。",
                        )

                    if clean_ticker:
                        args: dict[str, Any] = {"ticker": clean_ticker, "limit": 15}
                        if clean_query:
                            args["query"] = clean_query
                        payload = await rh.call_tool(
                            "alphaengine",
                            "transcript",
                            args,
                            user_id=principal.user_id,
                        )
                    else:
                        payload = await rh.call_tool(
                            "alphaengine",
                            "search_library",
                            {"query": clean_query or "", "limit": 15},
                            user_id=principal.user_id,
                        )
                    _raise_if_upstream_error(payload, "检索纪要列表失败。")
                    inner = (
                        payload.get("data")
                        if isinstance(payload.get("data"), dict)
                        else payload
                    )
                    sc = (
                        inner.get("structuredContent")
                        if isinstance(inner.get("structuredContent"), dict)
                        else {}
                    )
                    raw_items = (
                        inner.get("transcripts")
                        or sc.get("transcripts")
                        or sc.get("results")
                        or inner.get("results")
                        or payload.get("results")
                        or []
                    )
                    items: list[dict[str, Any]] = []
                    for it in raw_items[:15]:
                        if not isinstance(it, dict):
                            continue
                        did = str(
                            it.get("doc_id") or it.get("document_id") or it.get("id") or ""
                        ).strip()
                        if not did:
                            continue
                        items.append(
                            {
                                "transcript_id": did,
                                "title": str(it.get("title") or it.get("title_cn") or did)[:300],
                                "publish_time": it.get("publish_time") or it.get("date"),
                                "kind": it.get("kind"),
                                "companies": it.get("companies"),
                                "snippet": str(
                                    it.get("snippet") or it.get("summary") or ""
                                )[:300],
                            }
                        )
                    return {
                        "action": action,
                        "ticker": clean_ticker,
                        "query": clean_query,
                        "transcripts": items,
                        "count": len(items),
                    }

                raise McpToolError(
                    "invalid_argument",
                    "action 仅支持 list、search 或 get。",
                )

            return await run_tool(
                "transcript_lookup",
                scope="data:read",
                kind=tool_kind,
                args_summary={
                    "action": action,
                    "ticker": clean_ticker,
                    "query": clean_query,
                    "transcript_id": clean_tid,
                },
                upstream_sources=["alphaengine"],
                fn=_impl,
            )

    # 2. get_consensus_estimates
    if _cap_enabled(CapabilityId.ESTIMATES, active_caps):

        @server.tool(
            name="get_consensus_estimates",
            description="查询卖方一致预期数据，支持摘要（summary）、分项明细（detail）与业绩超预期记录（beat_miss）。",
            annotations=_READ_ONLY_ANNOTATIONS,
        )
        async def get_consensus_estimates(
            symbol: str,
            view: Literal["summary", "detail", "beat_miss"] = "summary",
            metric: str | None = None,
            periods: int = 6,
        ) -> dict[str, Any]:
            clean_symbol = str(symbol or "").strip().upper()
            clean_metric = str(metric).strip().lower() if metric else None
            safe_periods = max(1, min(int(periods), 12))

            async def _impl() -> dict[str, Any]:
                principal = current_mcp_principal()
                assert principal is not None
                if not clean_symbol:
                    raise McpToolError("invalid_argument", "symbol 不能为空。")
                rh = _resolve_client(client)
                payload = await rh.call_tool(
                    "estimates",
                    "consensus",
                    {"ticker": clean_symbol},
                    user_id=principal.user_id,
                )
                _raise_if_upstream_error(payload, "查询一致预期失败。")
                inner = (
                    payload.get("data")
                    if isinstance(payload.get("data"), dict)
                    else payload
                )

                rows: list[Any] = []
                if view == "beat_miss":
                    raw_rows = (
                        inner.get("beat_miss")
                        or inner.get("surprises")
                        or inner.get("earnings_history")
                        or inner.get("consensus_rows")
                        or []
                    )
                    if isinstance(raw_rows, list):
                        rows = raw_rows[:safe_periods]
                elif view == "detail":
                    raw_rows = (
                        inner.get("detail")
                        or inner.get("estimates")
                        or inner.get("periods")
                        or inner.get("consensus_rows")
                        or []
                    )
                    if isinstance(raw_rows, list):
                        rows = raw_rows[:safe_periods]
                else:
                    raw_rows = (
                        inner.get("consensus_rows")
                        or inner.get("summary")
                        or inner.get("estimates")
                        or inner.get("periods")
                        or []
                    )
                    if isinstance(raw_rows, list):
                        rows = raw_rows[:safe_periods]
                    elif isinstance(raw_rows, dict):
                        rows = [raw_rows]

                if clean_metric and rows:
                    filtered = [
                        r
                        for r in rows
                        if isinstance(r, dict)
                        and any(clean_metric in str(k).lower() or clean_metric in str(v).lower() for k, v in r.items())
                    ]
                    if filtered:
                        rows = filtered

                out: dict[str, Any] = {
                    "symbol": clean_symbol,
                    "view": view,
                    "currency": inner.get("currency") or payload.get("currency"),
                    "consensus_rows": rows,
                    "updated_at": inner.get("updated_at")
                    or inner.get("as_of")
                    or payload.get("retrieved_at"),
                }
                if not rows and isinstance(inner, dict):
                    out["snapshot"] = {
                        k: v
                        for k, v in inner.items()
                        if k not in ("_sources", "_declared_sources")
                    }
                return out

            return await run_tool(
                "get_consensus_estimates",
                scope="data:read",
                kind="data",
                args_summary={
                    "symbol": clean_symbol,
                    "view": view,
                    "metric": clean_metric,
                    "periods": safe_periods,
                },
                upstream_sources=["estimates"],
                fn=_impl,
            )

    # 3. cnhk_filings
    if _cap_enabled(CapabilityId.CN_HK, active_caps):

        @server.tool(
            name="cnhk_filings",
            description="检索港股与 A 股交易所公告列表（search）或按 doc_id 查询公告元数据与 PDF 链接（read，暂不支持全文）。",
            annotations=_READ_ONLY_ANNOTATIONS,
        )
        async def cnhk_filings(
            action: Literal["search", "read"],
            symbol_or_code: str | None = None,
            market: Literal["HK", "CN"] = "HK",
            query: str | None = None,
            doc_id: str | None = None,
            days: int = 90,
            offset_chars: int = 0,
            max_chars: int = DEFAULT_SLICE_CHARS,
        ) -> dict[str, Any]:
            norm_code = _normalize_cnhk_code(symbol_or_code, market)
            clean_query = str(query).strip() if query else None
            clean_doc_id = str(doc_id).strip() if doc_id else None
            safe_days = max(1, min(int(days), 365))

            async def _impl() -> dict[str, Any]:
                principal = current_mcp_principal()
                assert principal is not None
                rh = _resolve_client(client)

                if action == "search":
                    if not _is_valid_cnhk_code(norm_code):
                        raise McpToolError(
                            "invalid_argument",
                            "action='search' 必须提供可识别的 symbol_or_code（如港股 00700 / 700.HK 或 A 股 600519 / 600519.SH），请提供 symbol_or_code 后重试。",
                        )
                    end_d = _cnhk_today()
                    start_d = end_d - timedelta(days=safe_days)
                    upstream_limit = 100 if clean_query else 20
                    payload = await rh.call_tool(
                        "cnhk",
                        "filings",
                        {
                            "ticker": norm_code,
                            "start": start_d.isoformat(),
                            "end": end_d.isoformat(),
                            "limit": upstream_limit,
                        },
                        user_id=principal.user_id,
                    )
                    _raise_if_upstream_error(payload, "检索港 A 公告失败。")
                    raw_items = _extract_cnhk_raw_items(payload)
                    if clean_query:
                        needle = clean_query.lower()
                        raw_items = [
                            it
                            for it in raw_items
                            if needle in str(it.get("title") or it.get("name") or "").lower()
                        ]
                    items: list[dict[str, Any]] = []
                    for it in raw_items[:20]:
                        item_copy = dict(it)
                        cn_date = _extract_cnhk_date_cn(item_copy)
                        if cn_date:
                            item_copy["date"] = cn_date
                        built_doc_id = _build_cnhk_doc_id(norm_code, item_copy)
                        if built_doc_id is None:
                            continue
                        item_copy["doc_id"] = built_doc_id
                        items.append(item_copy)
                    out: dict[str, Any] = {
                        "action": "search",
                        "market": market,
                        "symbol_or_code": norm_code,
                        "query": clean_query,
                        "filings": items,
                        "count": len(items),
                    }
                    inner = (
                        payload.get("data")
                        if isinstance(payload.get("data"), dict)
                        else None
                    )
                    for meta_key in ("has_more", "pagination_complete"):
                        if meta_key in payload:
                            out[meta_key] = payload[meta_key]
                        elif inner is not None and meta_key in inner:
                            out[meta_key] = inner[meta_key]
                    return out

                if action == "read":
                    if not clean_doc_id:
                        raise McpToolError(
                            "invalid_argument",
                            "action='read' 必须提供 doc_id。",
                        )
                    target_ticker, target_date, target_digest = _parse_cnhk_doc_id(
                        clean_doc_id,
                        fallback_ticker=norm_code,
                    )
                    if not _is_valid_cnhk_code(target_ticker) or not target_digest:
                        raise McpToolError(
                            "invalid_argument",
                            "action='read' 需要由 search 返回的稳定 doc_id（格式 cnhk:<ticker>:<date>:<hash>），不支持按临时序号读取；请先调用 action='search' 获取。",
                        )
                    if target_date:
                        start_iso = target_date
                        end_iso = target_date
                    else:
                        end_d = _cnhk_today()
                        start_d = end_d - timedelta(days=safe_days)
                        start_iso = start_d.isoformat()
                        end_iso = end_d.isoformat()

                    payload = await rh.call_tool(
                        "cnhk",
                        "filings",
                        {
                            "ticker": target_ticker,
                            "start": start_iso,
                            "end": end_iso,
                            "limit": 100,
                        },
                        user_id=principal.user_id,
                    )
                    _raise_if_upstream_error(payload, "读取港 A 公告信息失败。")
                    candidates = _extract_cnhk_raw_items(payload)
                    # Compare the hash part (what the parser accepts beyond the full
                    # cnhk:<ticker>:<date>:<hash> form). Current ids win; an id saved
                    # before announcement_id existed is only used when it is unique.
                    def _digest_matches(it: dict[str, Any], *, legacy: bool) -> bool:
                        built = _build_cnhk_doc_id(target_ticker, it, legacy=legacy)
                        return bool(built) and built.rsplit(":", 1)[-1] == target_digest

                    matched: dict[str, Any] | None = next(
                        (it for it in candidates if _digest_matches(it, legacy=False)),
                        None,
                    )
                    if matched is None:
                        legacy_hits = [
                            it for it in candidates if _digest_matches(it, legacy=True)
                        ]
                        if len(legacy_hits) > 1:
                            raise McpToolError(
                                "conflict",
                                f"标识 {clean_doc_id} 对应同日多条同名公告，无法确定是哪一条；请重新调用 action='search' 获取当前 doc_id。",
                                retryable=False,
                            )
                        if legacy_hits:
                            matched = legacy_hits[0]
                    if matched is None:
                        if _is_cnhk_partial_or_page_error(payload):
                            raise McpToolError(
                                "upstream_error",
                                "港 A 公告上游查询未完整返回，暂无法确认该公告是否存在，请稍后重试。",
                                retryable=True,
                                retry_after_s=5,
                            )
                        raise McpToolError(
                            "not_found",
                            f"未找到标识为 {clean_doc_id} 的港 A 公告，请先调用 action='search' 获取最新 doc_id。",
                        )

                    title = str(
                        matched.get("title") or matched.get("name") or ""
                    ).strip()
                    filing_date = (
                        _extract_cnhk_date_cn(matched)
                        or str(matched.get("date") or "").strip()
                        or None
                    )
                    pdf_link = (
                        str(matched.get("pdf_link") or matched.get("url") or "").strip()
                        or None
                    )
                    if not title and not pdf_link:
                        raise McpToolError(
                            "not_found",
                            "未找到有效的港 A 公告元数据。",
                        )

                    raw_text = ""
                    for text_key in ("content", "text", "body"):
                        cand = matched.get(text_key)
                        if isinstance(cand, str) and cand.strip():
                            raw_text = cand
                            break
                    if raw_text:
                        safe_offset = max(0, int(offset_chars))
                        safe_max = max(1, min(int(max_chars), MAX_SLICE_CHARS))
                        sliced = slice_text(
                            raw_text, offset_chars=safe_offset, max_chars=safe_max
                        )
                        if not sliced["slice"]:
                            raise McpToolError(
                                "not_found",
                                "请求的分段偏移超出公告正文范围，未读取到正文内容。",
                            )
                        return {
                            "action": "read",
                            "doc_id": clean_doc_id,
                            "title": title or clean_doc_id,
                            "date": filing_date,
                            "pdf_link": pdf_link,
                            "full_text_supported": True,
                            "content_slice": sliced["slice"],
                            "offset_chars": sliced["offset_chars"],
                            "next_offset_chars": sliced["next_offset_chars"],
                            "truncated": sliced["truncated"],
                        }

                    return {
                        "action": "read",
                        "status": "metadata_only",
                        "full_text_supported": False,
                        "doc_id": clean_doc_id,
                        "title": title or clean_doc_id,
                        "date": filing_date,
                        "pdf_link": pdf_link,
                        "message": "暂不支持全文读取，请通过 pdf_link 查阅公告原件。",
                    }

                raise McpToolError(
                    "invalid_argument",
                    "action 仅支持 search 或 read。",
                )

            return await run_tool(
                "cnhk_filings",
                scope="data:read",
                kind="data",
                args_summary={
                    "action": action,
                    "symbol_or_code": norm_code,
                    "market": market,
                    "doc_id": clean_doc_id,
                    "days": safe_days,
                },
                upstream_sources=["cnhk"],
                fn=_impl,
            )


__all__ = ["register_mcp_gateway_tools"]
