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

from datetime import date, timedelta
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
                    inner = (
                        payload.get("data")
                        if isinstance(payload.get("data"), dict)
                        else payload
                    )
                    raw_text = ""
                    for candidate in (
                        inner.get("content"),
                        inner.get("text"),
                        inner.get("body"),
                        payload.get("content"),
                        payload.get("text"),
                    ):
                        if isinstance(candidate, str) and candidate:
                            raw_text = candidate
                            break
                    sliced = slice_text(
                        raw_text, offset_chars=safe_offset, max_chars=safe_max
                    )
                    return {
                        "action": "get",
                        "transcript_id": clean_tid,
                        "title": str(
                            inner.get("title")
                            or inner.get("title_cn")
                            or payload.get("title")
                            or clean_tid
                        ),
                        "publish_time": inner.get("publish_time") or payload.get("date"),
                        "content_slice": sliced["slice"],
                        "offset_chars": sliced["offset_chars"],
                        "next_offset_chars": sliced["next_offset_chars"],
                        "truncated": sliced["truncated"],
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
                    raw_items = (
                        inner.get("transcripts")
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
            description="检索港股与 A 股交易所公告列表（search）或按 doc_id 分段读取公告内容（read）。",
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
                    if not norm_code and not clean_query:
                        raise McpToolError(
                            "invalid_argument",
                            "action='search' 必须提供 symbol_or_code 或 query。",
                        )
                    if norm_code:
                        end_d = date.today()
                        start_d = end_d - timedelta(days=safe_days)
                        payload = await rh.call_tool(
                            "cnhk",
                            "filings",
                            {
                                "ticker": norm_code,
                                "start": start_d.isoformat(),
                                "end": end_d.isoformat(),
                                "limit": 20,
                            },
                            user_id=principal.user_id,
                        )
                    else:
                        payload = await rh.call_tool(
                            "cnhk",
                            "ask",
                            {"query": clean_query or "", "limit": 20},
                            user_id=principal.user_id,
                        )
                    _raise_if_upstream_error(payload, "检索港 A 公告失败。")
                    inner = (
                        payload.get("data")
                        if isinstance(payload.get("data"), dict)
                        else payload
                    )
                    raw_items = (
                        inner.get("filings")
                        or inner.get("items")
                        or inner.get("results")
                        or inner.get("rows")
                        or payload.get("results")
                        or []
                    )
                    items: list[dict[str, Any]] = []
                    for it in raw_items[:20]:
                        if isinstance(it, dict):
                            items.append(it)
                    if clean_query and norm_code and items:
                        needle = clean_query.lower()
                        filtered = [
                            it
                            for it in items
                            if needle in str(it.get("title") or it.get("name") or "").lower()
                        ]
                        if filtered:
                            items = filtered
                    return {
                        "action": "search",
                        "market": market,
                        "symbol_or_code": norm_code or None,
                        "query": clean_query,
                        "filings": items,
                        "count": len(items),
                    }

                if action == "read":
                    if not clean_doc_id:
                        raise McpToolError(
                            "invalid_argument",
                            "action='read' 必须提供 doc_id。",
                        )
                    safe_offset = max(0, int(offset_chars))
                    safe_max = max(1, min(int(max_chars), MAX_SLICE_CHARS))
                    if ":" in clean_doc_id:
                        payload = await rh.call_tool(
                            "federated",
                            "read",
                            {
                                "document": clean_doc_id,
                                "params": {"offset": safe_offset, "max_chars": safe_max},
                            },
                            user_id=principal.user_id,
                        )
                    else:
                        payload = await rh.call_tool(
                            "cnhk",
                            "ask",
                            {
                                "query": f"read filing {clean_doc_id}",
                                "ticker": norm_code or None,
                                "limit": 10,
                            },
                            user_id=principal.user_id,
                        )
                    _raise_if_upstream_error(payload, "读取港 A 公告内容失败。")
                    inner = (
                        payload.get("data")
                        if isinstance(payload.get("data"), dict)
                        else payload
                    )
                    raw_text = ""
                    for candidate in (
                        inner.get("content"),
                        inner.get("text"),
                        inner.get("body"),
                        payload.get("content"),
                        payload.get("text"),
                    ):
                        if isinstance(candidate, str) and candidate:
                            raw_text = candidate
                            break
                    sliced = slice_text(
                        raw_text, offset_chars=safe_offset, max_chars=safe_max
                    )
                    return {
                        "action": "read",
                        "doc_id": clean_doc_id,
                        "title": str(inner.get("title") or payload.get("title") or clean_doc_id),
                        "content_slice": sliced["slice"],
                        "offset_chars": sliced["offset_chars"],
                        "next_offset_chars": sliced["next_offset_chars"],
                        "truncated": sliced["truncated"],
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
