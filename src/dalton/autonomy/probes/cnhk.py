"""CN/HK filings probe: zero-token check for new A-share and HKEX CNINFO filings via researchdata bridge."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import logging
import math
import os
import re
import time
from typing import Any, Callable, Optional
import urllib.request
from zoneinfo import ZoneInfo

from src.dalton.autonomy.backoff import next_backoff_minutes
from src.dalton.autonomy.probes import ProbeSignal

logger = logging.getLogger(__name__)

ET_TZ = ZoneInfo("America/New_York")
CNHK_PROBE_REQUEST_DEADLINE_S: float = 8.0
CNHK_PROBE_RETURN_MARGIN_S: float = 1.5
CNHK_PROBE_HTTP_TIMEOUT_MARGIN_S: float = 2.0
CNHK_PROBE_STEP_TIMEOUT_S: float = CNHK_PROBE_REQUEST_DEADLINE_S + CNHK_PROBE_HTTP_TIMEOUT_MARGIN_S + 1.0
CNHK_PROBE_TOTAL_BUDGET_S: float = 25.0
CNHK_PROBE_NEW_DATES_BUDGET_RATIO: float = 0.4
DEFAULT_INITIAL_LOOKBACK_DAYS: int = 3
CNHK_FILINGS_QUERY_LIMIT: int = 50
MAX_SEEN_CNHK_FILINGS: int = 200
_LAST_UNCONFIGURED_WARN_AT: float = 0.0

_TRAD_TO_SIMP_TABLE: dict[int, int] = str.maketrans(
    "業績預須購關連會議開報變辭資產組問詢監調減計劃終屆滿實財務佈",
    "业绩预须购关连会议开报变辞资产组问询监调减计划终届满实财务布",
)

P1_KEYWORD_RULES: dict[str, tuple[str, ...]] = {
    "earnings": (
        "年度报告",
        "半年度报告",
        "季度报告",
        "业绩快报",
        "年度业绩",
        "中期业绩",
        "季度业绩",
        "末期业绩",
        "业绩公告",
        "业绩公布",
        "全年业绩",
        "财务业绩",
        "年度業績",
        "中期業績",
        "季度業績",
        "末期業績",
        "業績公告",
    ),
    "forecast": (
        "业绩预告",
        "盈利警告",
        "盈警",
        "盈利预告",
        "正面盈利预告",
        "盈利預告",
        "正面盈利預告",
    ),
    "restructuring": (
        "重大资产重组",
        "须予披露的交易",
        "主要交易",
        "非常重大的收购",
        "关连交易",
        "須予披露的交易",
        "非常重大的收購",
        "關連交易",
    ),
    "regulatory_inquiry": (
        "问询函",
        "关注函",
        "监管函",
        "立案调查",
    ),
    "shareholder_reduction": (
        "减持计划",
        "减持股份计划",
    ),
    # Board-meeting dates announce an upcoming results release. Next-day
    # disclosure returns, appointments and generic "changes" are routine for
    # large HK issuers (daily buyback filers) and stay P2.
    "hk_corporate_actions": (
        "董事会会议召开日期",
        "董事會會議召開日期",
    ),
}

P1_KEYWORDS: tuple[str, ...] = tuple(
    kw for group in P1_KEYWORD_RULES.values() for kw in group
)

P1_NEGATION_KEYWORDS: tuple[str, ...] = (
    "不减持",
    "未减持",
    "终止",
    "不予",
    "届满",
    "未实施",
    "不存在",
)


def normalize_cnhk_text(text: str) -> str:
    """Normalize Traditional Chinese characters in CN/HK filing titles into Simplified Chinese for keyword matching."""
    return (text or "").translate(_TRAD_TO_SIMP_TABLE)


def normalize_hk_ticker(ticker: str) -> str:
    """Normalize a Hong Kong ticker (``700``, ``0700.HK``, ``00700.HK``, ``HK700``) into 5-digit zero-padded form (``00700``)."""
    t = (ticker or "").strip().upper()
    m_suf = re.fullmatch(r"(\d{1,5})\.HK", t)
    if m_suf:
        return m_suf.group(1).zfill(5)
    m_pref = re.fullmatch(r"HK(\d{1,5})", t)
    if m_pref:
        return m_pref.group(1).zfill(5)
    if re.fullmatch(r"\d{1,5}", t):
        return t.zfill(5)
    return t


def normalize_cn_ticker(ticker: str) -> str:
    """Normalize an A-share ticker into canonical ``DDDDDD.{SS|SZ|BJ}`` form."""
    t = (ticker or "").strip().upper()
    m_pref = re.fullmatch(r"(SH|SZ|BJ)(\d{6})", t)
    if m_pref:
        pref, digits = m_pref.group(1), m_pref.group(2)
        suffix = ".SS" if pref == "SH" else (".SZ" if pref == "SZ" else ".BJ")
        return f"{digits}{suffix}"
    if t.endswith(".SH"):
        return f"{t[:-3]}.SS"
    if t.endswith((".SS", ".SZ", ".BJ")):
        return t
    if re.fullmatch(r"\d{6}", t):
        if t.startswith(("920", "4", "8")):
            return f"{t}.BJ"
        if t.startswith(("900", "5", "6", "9")):
            return f"{t}.SS"
        if t.startswith(("0", "1", "2", "3")):
            return f"{t}.SZ"
    return t


def classify_cnhk_ticker(ticker: str) -> tuple[str, Optional[str]]:
    """Classify ``ticker`` as ``('cn', code6)``, ``('hk', code5)``, or ``('other', None)``."""
    t = (ticker or "").strip().upper()
    if not t or t == "UNKNOWN":
        return "other", None
    m_pref = re.fullmatch(r"(SH|SZ|BJ)(\d{6})", t)
    if m_pref:
        return "cn", m_pref.group(2)
    m_suf = re.fullmatch(r"(\d{6})\.(SS|SZ|SH|BJ)", t)
    if m_suf:
        return "cn", m_suf.group(1)
    if re.fullmatch(r"\d{6}", t):
        return "cn", t
    if re.fullmatch(r"(\d{1,5})\.HK", t) or re.fullmatch(r"HK(\d{1,5})", t) or re.fullmatch(r"\d{1,5}", t):
        return "hk", normalize_hk_ticker(t)
    return "other", None


def compute_cnhk_filing_hash(f_date: str, title: str, pdf_link: str) -> str:
    """Return deterministic SHA-256 hex digest for ``date|title|pdf_link``."""
    raw = f"{(f_date or '').strip()}|{(title or '').strip()}|{(pdf_link or '').strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def classify_cnhk_priority(title: str, category: str = "") -> str:
    """Classify announcement priority as P1 or P2 based on ``P1_KEYWORD_RULES`` and ``P1_NEGATION_KEYWORDS``."""
    title_str = normalize_cnhk_text(title or "")
    if any(normalize_cnhk_text(neg) in title_str for neg in P1_NEGATION_KEYWORDS):
        return "P2"
    combined = f"{title_str} {normalize_cnhk_text(category or '')}"
    for kw in P1_KEYWORDS:
        if normalize_cnhk_text(kw) in combined:
            return "P1"
    return "P2"


def _resolve_cnhk_probe_transport() -> tuple[str, str, str]:
    """Resolve active CN/HK probe transport `(mode, url, bearer_token)` via `resolve_connector_cutover_state()`.

    Returns:
    - `("research_host", "<base>/mcp/cnhk", "<research_host_token>")` when Batch 4 connectors are active
      (`b4_forwarding` / `b4_discord_only`) and `CapabilityId.CN_HK` is enabled.
    - `("bridge", "<bridge_mcp_url>", "")` in `b3b_steady` (including `B4 -> b3b_steady` rollback)
      when `CapabilityId.RESEARCHDATA_BRIDGE` and `CapabilityId.CN_HK` are enabled.
    - `("conflict", "", "")` on `cutover_mode_conflict` (fail-closed).
    - `("disabled", "", "")` when disabled or unconfigured.
    """
    from src.dalton.capabilities import (
        CapabilityId,
        ConnectorCutoverState,
        has_capability,
        resolve_connector_cutover_state,
    )
    from src.dalton.settings import (
        get_dalton_research_host_base_url,
        get_dalton_research_host_token,
    )

    state = resolve_connector_cutover_state()
    if state is ConnectorCutoverState.CUTOVER_MODE_CONFLICT:
        return "conflict", "", ""
    if not has_capability(CapabilityId.CN_HK):
        return "disabled", "", ""
    if state in (ConnectorCutoverState.B4_FORWARDING, ConnectorCutoverState.B4_DISCORD_ONLY):
        base_url = get_dalton_research_host_base_url().strip()
        if not base_url:
            return "disabled", "", ""
        token = get_dalton_research_host_token().strip()
        return "research_host", f"{base_url.rstrip('/')}/mcp/cnhk", token
    if state is ConnectorCutoverState.CORE_SPLIT_PUBLIC:
        return "disabled", "", ""
    # b3b_steady (pre-cutover or B4 -> b3b_steady rollback): legacy bridge fallback
    if not has_capability(CapabilityId.RESEARCHDATA_BRIDGE):
        return "disabled", "", ""
    bridge_url = os.environ.get("DALTON_BRIDGE_MCP_URL") or ""
    if not bridge_url:
        # The deployment's configured bridge address (reachable from the backend
        # container, e.g. host.docker.internal); a 127.0.0.1 default inside a
        # container dials the container itself.
        from src.dalton.settings import get_dalton_researchdata_url

        bridge_url = get_dalton_researchdata_url()
    if not bridge_url:
        token = os.environ.get("DALTON_BRIDGE_TOKEN") or ""
        if token:
            from src.dalton.settings import get_dalton_bridge_base_url

            base_url = get_dalton_bridge_base_url().rstrip("/")
            if base_url:
                bridge_url = f"{base_url}/mcp/{token}"
    if not bridge_url:
        return "disabled", "", ""
    return "bridge", bridge_url, ""


def _resolve_bridge_url() -> str:
    mode, url, _token = _resolve_cnhk_probe_transport()
    if mode in ("research_host", "bridge"):
        return url
    return ""


def build_cnhk_filings_request(
    ticker: str,
    start: str,
    end: str,
    limit: int = 50,
    *,
    start_page: Optional[int] = None,
    max_pages: Optional[int] = None,
    deadline_at: Optional[float] = None,
    deadline_s: Optional[float] = None,
    use_connector: Optional[bool] = None,
) -> tuple[str, dict[str, Any]]:
    """Build tool name and arguments for CN/HK CNINFO filings probe.

    When `use_connector` is True (or omitted while Batch 4 connectors are active via
    `resolve_connector_cutover_state()`), emits `("filings", {...})` for `:8951/mcp/cnhk`.
    Otherwise emits the legacy bridge `("finance", {"route": "cn-hk", "operation": "filings", ...})`.
    """
    if use_connector is None:
        from src.dalton.capabilities import is_batch4_connectors_enabled

        eff_connector = is_batch4_connectors_enabled()
    else:
        eff_connector = bool(use_connector)

    arguments: dict[str, Any] = {
        "ticker": ticker,
        "start": start,
        "end": end,
        "limit": limit,
    }
    if not eff_connector:
        arguments = {
            "route": "cn-hk",
            "operation": "filings",
            **arguments,
        }
    params: dict[str, Any] = {}
    if start_page is not None and int(start_page) > 1:
        params["start_page"] = int(start_page)
    if max_pages is not None and int(max_pages) >= 1:
        params["max_pages"] = int(max_pages)
    if (
        deadline_at is not None
        and not isinstance(deadline_at, bool)
        and math.isfinite(float(deadline_at))
        and 0 < float(deadline_at) < 1e11
    ):
        params["deadline_at"] = round(float(deadline_at), 3)
    elif (
        deadline_s is not None
        and not isinstance(deadline_s, bool)
        and math.isfinite(float(deadline_s))
        and float(deadline_s) > 0
    ):
        params["deadline_s"] = round(min(float(deadline_s), 600.0), 3)
    if params:
        arguments["params"] = params
    return ("filings", arguments) if eff_connector else ("finance", arguments)


def _resolve_request_deadline_at(
    *,
    deadline_at: Optional[float],
    deadline_s: Optional[float],
    now_ts: float,
) -> float:
    if (
        deadline_at is not None
        and not isinstance(deadline_at, bool)
        and math.isfinite(float(deadline_at))
        and 0 < float(deadline_at) < 1e11
    ):
        return round(float(deadline_at), 3)
    eff_deadline_s = (
        float(deadline_s)
        if (
            deadline_s is not None
            and not isinstance(deadline_s, bool)
            and math.isfinite(float(deadline_s))
            and float(deadline_s) > 0
        )
        else CNHK_PROBE_REQUEST_DEADLINE_S
    )
    return round(now_ts + eff_deadline_s, 3)


def _fetch_bridge_route_sync(
    *,
    bridge_url: str,
    ticker: str,
    start: str,
    end: str,
    limit: int = 50,
    timeout_s: Optional[float] = None,
    start_page: Optional[int] = None,
    max_pages: Optional[int] = None,
    deadline_at: Optional[float] = None,
    deadline_s: Optional[float] = None,
    wall_clock: Callable[[], float] = time.time,
    bearer_token: str = "",
    use_connector: Optional[bool] = None,
) -> dict[str, Any]:
    """Call CN/HK filings endpoint (`:8951/mcp/cnhk` in Batch 4, legacy bridge in `b3b_steady`) synchronously."""
    global _LAST_UNCONFIGURED_WARN_AT
    if not bridge_url:
        now_mono = time.monotonic()
        if _LAST_UNCONFIGURED_WARN_AT == 0.0 or (now_mono - _LAST_UNCONFIGURED_WARN_AT) >= 3600.0:
            _LAST_UNCONFIGURED_WARN_AT = now_mono
            if use_connector:
                logger.warning(
                    "[DALTON_CNHK_PROBE] DALTON_RESEARCH_HOST_URL is not configured; probe degraded (ticker=%s).",
                    ticker,
                )
            else:
                logger.warning(
                    "[DALTON_CNHK_PROBE] neither DALTON_BRIDGE_MCP_URL nor DALTON_BRIDGE_TOKEN is configured; probe degraded (ticker=%s).",
                    ticker,
                )
        return {"ok": False, "error": "bridge_unconfigured"}

    now_ts = float(wall_clock())
    eff_deadline_at = _resolve_request_deadline_at(
        deadline_at=deadline_at,
        deadline_s=deadline_s,
        now_ts=now_ts,
    )
    min_http_timeout_s = max(0.5, (eff_deadline_at - now_ts) + CNHK_PROBE_HTTP_TIMEOUT_MARGIN_S)
    if timeout_s is None:
        eff_timeout_s = min_http_timeout_s
    elif deadline_at is not None or deadline_s is not None:
        eff_timeout_s = max(float(timeout_s), min_http_timeout_s)
    else:
        eff_timeout_s = float(timeout_s)

    eff_connector = (
        bool(use_connector)
        if use_connector is not None
        else ("/mcp/cnhk" in str(bridge_url))
    )
    tool_name, arguments = build_cnhk_filings_request(
        ticker=ticker,
        start=start,
        end=end,
        limit=limit,
        start_page=start_page,
        max_pages=max_pages,
        deadline_at=eff_deadline_at,
        use_connector=eff_connector,
    )
    payload = {
        "jsonrpc": "2.0",
        "id": f"probe-cnhk-filings-{ticker}",
        "method": "tools/call",
        "params": {
            "name": tool_name,
            "arguments": arguments,
        },
    }
    headers: dict[str, str] = {"Content-Type": "application/json", "Accept": "application/json"}
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    data_bytes = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        bridge_url,
        data=data_bytes,
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=eff_timeout_s) as resp:
        raw = json.loads(resp.read().decode("utf-8", errors="replace"))

    if not isinstance(raw, dict):
        return {"ok": False, "error": "invalid_jsonrpc_response"}
    if raw.get("error"):
        return {"ok": False, "error": str(raw.get("error"))}

    result = raw.get("result")
    if not isinstance(result, dict):
        if "ok" in raw or "rows" in raw or "filings" in raw:
            return raw
        return {"ok": False, "error": "missing_result"}
    if result.get("isError"):
        return {"ok": False, "error": "mcp_is_error"}

    content_list = result.get("content") or []
    for block in content_list:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        try:
            parsed = json.loads(block.get("text") or "{}")
        except Exception:
            continue
        if isinstance(parsed, dict):
            return parsed

    if isinstance(result.get("structuredContent"), dict):
        return dict(result["structuredContent"])
    return {"ok": False, "error": "empty_bridge_content"}


async def _query_bridge_cnhk_filings(
    *,
    ticker: str,
    start: str,
    end: str,
    limit: int = 50,
    allow_network: bool = True,
    start_page: Optional[int] = None,
    max_pages: Optional[int] = None,
    deadline_at: Optional[float] = None,
    deadline_s: Optional[float] = None,
    wall_clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Query CNINFO filings for A-share and HK ``ticker`` via researchdata bridge in a worker thread."""
    if not allow_network:
        return {"ok": True, "rows": []}
    mode, resolved_url, bearer_token = _resolve_cnhk_probe_transport()
    bridge_url = _resolve_bridge_url()
    if mode == "conflict" and not bridge_url:
        return {"ok": False, "error": "cutover_mode_conflict"}
    eff_connector = (
        (mode == "research_host" and bridge_url == resolved_url)
        or ("/mcp/cnhk" in str(bridge_url))
    )
    eff_bearer = bearer_token if (eff_connector and bridge_url == resolved_url) else ""
    now_ts = float(wall_clock())
    eff_deadline_at = _resolve_request_deadline_at(
        deadline_at=deadline_at,
        deadline_s=deadline_s,
        now_ts=now_ts,
    )
    http_timeout_s = max(0.5, (eff_deadline_at - now_ts) + CNHK_PROBE_HTTP_TIMEOUT_MARGIN_S)
    step_timeout_s = http_timeout_s + 1.0
    fetch_kwargs: dict[str, Any] = {
        "bridge_url": bridge_url,
        "ticker": ticker,
        "start": start,
        "end": end,
        "limit": limit,
        "timeout_s": http_timeout_s,
        "deadline_at": eff_deadline_at,
        "wall_clock": wall_clock,
    }
    if eff_connector:
        fetch_kwargs["use_connector"] = True
        if eff_bearer:
            fetch_kwargs["bearer_token"] = eff_bearer
    if start_page is not None and int(start_page) > 1:
        fetch_kwargs["start_page"] = int(start_page)
    if max_pages is not None and int(max_pages) >= 1:
        fetch_kwargs["max_pages"] = int(max_pages)
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                _fetch_bridge_route_sync,
                **fetch_kwargs,
            ),
            timeout=step_timeout_s,
        )
    except Exception as exc:
        logger.warning(
            "[DALTON_CNHK_PROBE] bridge query failed for ticker=%s (%s..%s): %s",
            ticker,
            start,
            end,
            exc,
        )
        return {"ok": False, "error": str(exc)}


@dataclass(frozen=True)
class _FilingsPageInfo:
    is_ok: bool
    rows: list[dict[str, Any]]
    is_truncated: bool
    pagination_complete: Optional[bool]
    next_page: Optional[int]
    page_error: Optional[str] = None
    pages_fetched: Optional[int] = None


def _parse_positive_int(val: Any) -> Optional[int]:
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val >= 1 else None
    if isinstance(val, str) and val.strip().isdigit():
        parsed = int(val.strip())
        return parsed if parsed >= 1 else None
    return None


def _parse_non_negative_int(val: Any) -> Optional[int]:
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val >= 0 else None
    if isinstance(val, str) and val.strip().isdigit():
        return int(val.strip())
    return None


def _extract_page_error(container: dict[str, Any]) -> Optional[str]:
    raw_err = container.get("page_error")
    if isinstance(raw_err, str) and raw_err.strip():
        return raw_err.strip()
    return None


def _container_covered_count(container: dict[str, Any], row_count: int) -> int:
    page_size = _parse_positive_int(container.get("page_size"))
    last_page = _parse_positive_int(container.get("last_page"))
    if last_page is not None and page_size is not None:
        return max(row_count, last_page * page_size)
    start_page = _parse_positive_int(container.get("start_page"))
    if start_page is not None and start_page > 1 and page_size is not None:
        return (start_page - 1) * page_size + row_count
    return row_count


def _extract_explicit_pagination_complete(container: dict[str, Any]) -> Optional[bool]:
    pag_complete = container.get("pagination_complete")
    if isinstance(pag_complete, bool):
        return pag_complete
    if isinstance(pag_complete, str):
        low = pag_complete.strip().lower()
        if low == "true":
            return True
        if low == "false":
            return False
    return None


def _response_indicates_truncation(container: dict[str, Any], row_count: int) -> bool:
    """Return True when a bridge/script payload signals incomplete pagination."""
    for key in ("has_more", "hasMore", "truncated", "incomplete"):
        val = container.get(key)
        if val is True or (isinstance(val, str) and val.strip().lower() == "true"):
            return True
    if _extract_explicit_pagination_complete(container) is False:
        return True
    if _parse_positive_int(container.get("next_page")) is not None:
        return True
    covered = _container_covered_count(container, row_count)
    for total_key in ("total_count", "totalAnnouncement", "totalRecordNum", "total"):
        raw_total = container.get(total_key)
        if isinstance(raw_total, int) and not isinstance(raw_total, bool):
            if raw_total > covered:
                return True
        elif isinstance(raw_total, str) and raw_total.strip().isdigit():
            if int(raw_total.strip()) > covered:
                return True
    return False


def _extract_filings_page_info(raw_resp: Any) -> _FilingsPageInfo:
    """Unwrap bridge response into rows, truncation flag, completeness, resume page, and page error."""
    if isinstance(raw_resp, list):
        return _FilingsPageInfo(
            is_ok=True,
            rows=[x for x in raw_resp if isinstance(x, dict)],
            is_truncated=False,
            pagination_complete=None,
            next_page=None,
            page_error=None,
            pages_fetched=None,
        )
    if not isinstance(raw_resp, dict):
        return _FilingsPageInfo(False, [], False, None, None, page_error="invalid_response")
    if raw_resp.get("ok") is False or raw_resp.get("isError") is True:
        err_msg = str(raw_resp.get("error") or raw_resp.get("page_error") or "bridge_error").strip()
        return _FilingsPageInfo(False, [], False, None, None, page_error=err_msg or "bridge_error")
    inner = raw_resp.get("data")
    if isinstance(inner, dict):
        if inner.get("ok") is False or inner.get("isError") is True:
            err_msg = str(inner.get("error") or inner.get("page_error") or "bridge_error").strip()
            return _FilingsPageInfo(False, [], False, None, None, page_error=err_msg or "bridge_error")
        candidates = (
            inner.get("rows")
            or inner.get("filings")
            or inner.get("items")
            or inner.get("results")
            or inner.get("data")
        )
        rows = [x for x in candidates if isinstance(x, dict)] if isinstance(candidates, list) else []
        page_error = _extract_page_error(inner) or _extract_page_error(raw_resp)
        pages_fetched = _parse_non_negative_int(inner.get("pages_fetched"))
        if pages_fetched is None:
            pages_fetched = _parse_non_negative_int(raw_resp.get("pages_fetched"))
        truncated = (
            bool(page_error)
            or _response_indicates_truncation(inner, len(rows))
            or _response_indicates_truncation(raw_resp, len(rows))
        )
        explicit_complete = _extract_explicit_pagination_complete(inner)
        if explicit_complete is None:
            explicit_complete = _extract_explicit_pagination_complete(raw_resp)
        pagination_complete: Optional[bool] = False if truncated else explicit_complete
        next_page = (
            _parse_positive_int(inner.get("next_page"))
            or _parse_positive_int(raw_resp.get("next_page"))
        )
        return _FilingsPageInfo(
            is_ok=True,
            rows=rows,
            is_truncated=truncated,
            pagination_complete=pagination_complete,
            next_page=next_page if truncated else None,
            page_error=page_error,
            pages_fetched=pages_fetched,
        )
    candidates = (
        raw_resp.get("rows")
        or raw_resp.get("filings")
        or raw_resp.get("items")
        or raw_resp.get("results")
        or (raw_resp.get("data") if isinstance(raw_resp.get("data"), list) else None)
    )
    rows = [x for x in candidates if isinstance(x, dict)] if isinstance(candidates, list) else []
    page_error = _extract_page_error(raw_resp)
    pages_fetched = _parse_non_negative_int(raw_resp.get("pages_fetched"))
    truncated = bool(page_error) or _response_indicates_truncation(raw_resp, len(rows))
    explicit_complete = _extract_explicit_pagination_complete(raw_resp)
    pagination_complete = False if truncated else explicit_complete
    next_page = _parse_positive_int(raw_resp.get("next_page"))
    return _FilingsPageInfo(
        is_ok=True,
        rows=rows,
        is_truncated=truncated,
        pagination_complete=pagination_complete,
        next_page=next_page if truncated else None,
        page_error=page_error,
        pages_fetched=pages_fetched,
    )


def _extract_filings_meta(raw_resp: Any) -> tuple[bool, list[dict[str, Any]], bool]:
    """Unwrap bridge response into ``(is_ok, rows, is_truncated)``."""
    info = _extract_filings_page_info(raw_resp)
    return info.is_ok, info.rows, info.is_truncated


def _extract_filings_from_response(raw_resp: Any) -> tuple[bool, list[dict[str, Any]]]:
    """Unwrap bridge response into ``(is_ok, rows)``."""
    is_ok, rows, _truncated = _extract_filings_meta(raw_resp)
    return is_ok, rows


def _parse_iso_date(val: Any) -> Optional[date]:
    if not val:
        return None
    try:
        return date.fromisoformat(str(val).strip()[:10])
    except ValueError:
        return None


def _is_page_in_backoff(
    page_backoff: Optional[dict[str, dict[str, Any]]],
    date_str: str,
    page: int,
    now_utc: datetime,
) -> tuple[bool, Optional[str]]:
    """Return ``(True, not_before_iso)`` when ``(date_str, page)`` is inside its time-backoff window."""
    if not page_backoff:
        return False, None
    entry = page_backoff.get(date_str)
    if not isinstance(entry, dict):
        return False, None
    entry_page = _parse_positive_int(entry.get("page"))
    if entry_page is not None and entry_page != page:
        return False, None
    not_before_raw = entry.get("not_before")
    if not not_before_raw:
        return False, None
    try:
        nb = datetime.fromisoformat(str(not_before_raw).replace("Z", "+00:00"))
        if nb.tzinfo is None:
            nb = nb.replace(tzinfo=timezone.utc)
        if now_utc < nb:
            return True, nb.isoformat()
    except ValueError:
        return False, None
    return False, None


def _record_page_backoff(
    page_backoff: dict[str, dict[str, Any]],
    date_str: str,
    page: int,
    error: str,
    now_utc: datetime,
) -> None:
    """Increment time-based backoff strictly for ``(date_str, page)``."""
    prev = page_backoff.get(date_str)
    prev_attempt = 0
    if isinstance(prev, dict) and _parse_positive_int(prev.get("page")) == page:
        prev_attempt = _parse_non_negative_int(prev.get("attempt")) or 0
    attempt = prev_attempt + 1
    wait_mins = next_backoff_minutes(attempt)
    not_before = now_utc + timedelta(minutes=wait_mins)
    page_backoff[date_str] = {
        "page": page,
        "attempt": attempt,
        "wait_minutes": wait_mins,
        "not_before": not_before.isoformat(),
        "last_error": str(error)[:240],
        "updated_at": now_utc.isoformat(),
    }


async def _fetch_window_filings_recursive(
    *,
    cn_code: str,
    norm_ticker: str,
    win_start: date,
    win_end: date,
    limit: int,
    allow_network: bool,
    truncated_dates: list[str],
    failed_dates: list[str],
    resume_pages: dict[str, int],
    clock: Callable[[], float],
    deadline: float,
    max_pages: Optional[int] = None,
    request_deadline_s: float = CNHK_PROBE_REQUEST_DEADLINE_S,
    wall_clock: Callable[[], float] = time.time,
    page_backoff: Optional[dict[str, dict[str, Any]]] = None,
    gap_dates: Optional[set[date]] = None,
    now_utc: Optional[datetime] = None,
) -> tuple[bool, bool, Optional[date], list[dict[str, Any]]]:
    """Fetch filings for ``[win_start, win_end]``, recursively halving the window when saturated or truncated.

    Returns ``(had_error, is_complete, contiguous_completed_end, rows)``.
    When an existing gap sits before ``win_end``, reserves ~40% of remaining budget to scan newer
    dates after the gap first so old gaps cannot starve new filings, then resumes the old gap with
    whatever budget remains. Same-page failures record per-(day, page) backoff in ``page_backoff``
    so only the failing page waits while newer dates continue scanning normally.
    """
    start_s = win_start.isoformat()
    end_s = win_end.isoformat()
    now_mono = clock()
    remaining_s = deadline - now_mono
    min_usable_budget_s = (
        CNHK_PROBE_RETURN_MARGIN_S if request_deadline_s > CNHK_PROBE_RETURN_MARGIN_S else 0.0
    )
    if remaining_s <= min_usable_budget_s:
        return False, False, None, []

    eff_now_utc = now_utc if now_utc is not None else datetime.now(timezone.utc)
    is_single_day = win_start >= win_end

    # Collect known gap dates inside this window (resume pages, unresolved dates, per-page backoffs).
    in_window_gaps: set[date] = set()
    for ds in resume_pages:
        parsed = _parse_iso_date(ds)
        if parsed is not None and win_start <= parsed <= win_end:
            in_window_gaps.add(parsed)
    if page_backoff:
        for ds in page_backoff:
            parsed = _parse_iso_date(ds)
            if parsed is not None and win_start <= parsed <= win_end:
                in_window_gaps.add(parsed)
    if gap_dates:
        for gd in gap_dates:
            if win_start <= gd <= win_end:
                in_window_gaps.add(gd)

    # Reserve ~40% of remaining budget for newer dates strictly after the latest known gap first,
    # then spend the remaining total budget resuming the old gap region.
    if (not is_single_day) and in_window_gaps:
        latest_gap = max(in_window_gaps)
        if latest_gap < win_end:
            new_budget_s = remaining_s * CNHK_PROBE_NEW_DATES_BUDGET_RATIO
            new_deadline = min(deadline, now_mono + new_budget_s)
            err_new, comp_new, end_new, new_rows = await _fetch_window_filings_recursive(
                cn_code=cn_code,
                norm_ticker=norm_ticker,
                win_start=latest_gap + timedelta(days=1),
                win_end=win_end,
                limit=limit,
                allow_network=allow_network,
                truncated_dates=truncated_dates,
                failed_dates=failed_dates,
                resume_pages=resume_pages,
                clock=clock,
                deadline=new_deadline,
                max_pages=max_pages,
                request_deadline_s=request_deadline_s,
                wall_clock=wall_clock,
                page_backoff=page_backoff,
                gap_dates=gap_dates,
                now_utc=eff_now_utc,
            )
            err_old, comp_old, end_old, old_rows = await _fetch_window_filings_recursive(
                cn_code=cn_code,
                norm_ticker=norm_ticker,
                win_start=win_start,
                win_end=latest_gap,
                limit=limit,
                allow_network=allow_network,
                truncated_dates=truncated_dates,
                failed_dates=failed_dates,
                resume_pages=resume_pages,
                clock=clock,
                deadline=deadline,
                max_pages=max_pages,
                request_deadline_s=request_deadline_s,
                wall_clock=wall_clock,
                page_backoff=page_backoff,
                gap_dates=gap_dates,
                now_utc=eff_now_utc,
            )
            had_error = err_old or err_new
            combined_rows = [*old_rows, *new_rows]
            if not comp_old:
                return had_error, False, end_old, combined_rows
            if not comp_new:
                return had_error, False, (end_new if end_new is not None else latest_gap), combined_rows
            return had_error, True, win_end, combined_rows

    has_pending_resume = (not is_single_day) and bool(in_window_gaps)

    if has_pending_resume:
        rows: list[dict[str, Any]] = []
        should_split = True
    else:
        start_page = resume_pages.get(start_s, 1) if is_single_day else 1
        if not isinstance(start_page, int) or isinstance(start_page, bool) or start_page < 1:
            start_page = 1
        if is_single_day:
            in_page_bo, page_nb_iso = _is_page_in_backoff(page_backoff, start_s, start_page, eff_now_utc)
            if in_page_bo:
                logger.info(
                    "[DALTON_CNHK_PROBE] skipping backed-off page for %s on %s page=%d until %s",
                    norm_ticker,
                    start_s,
                    start_page,
                    page_nb_iso,
                )
                return False, False, None, []
        req_budget_s = min(request_deadline_s, remaining_s)
        req_deadline_at = round(float(wall_clock()) + req_budget_s, 3)
        query_kwargs: dict[str, Any] = {
            "ticker": cn_code,
            "start": start_s,
            "end": end_s,
            "limit": limit,
            "allow_network": allow_network,
            "deadline_at": req_deadline_at,
        }
        if wall_clock is not time.time:
            query_kwargs["wall_clock"] = wall_clock
        if is_single_day and start_page > 1:
            query_kwargs["start_page"] = start_page
        if max_pages is not None and int(max_pages) >= 1:
            query_kwargs["max_pages"] = int(max_pages)
        try:
            raw_resp = await _query_bridge_cnhk_filings(**query_kwargs)
        except Exception as exc:
            logger.warning(
                "[DALTON_CNHK_PROBE] unexpected error querying filings for %s (%s..%s): %s",
                norm_ticker,
                start_s,
                end_s,
                exc,
            )
            if start_s not in failed_dates:
                failed_dates.append(start_s)
            if is_single_day and page_backoff is not None and (start_page > 1 or start_s in resume_pages):
                _record_page_backoff(page_backoff, start_s, start_page, str(exc), eff_now_utc)
                return False, False, None, []
            return True, False, None, []

        page_info = _extract_filings_page_info(raw_resp)
        if not page_info.is_ok:
            if start_s not in failed_dates:
                failed_dates.append(start_s)
            if is_single_day and page_backoff is not None and (start_page > 1 or start_s in resume_pages):
                _record_page_backoff(
                    page_backoff,
                    start_s,
                    start_page,
                    page_info.page_error or "bridge_error",
                    eff_now_utc,
                )
                return False, False, None, []
            return True, False, None, []

        rows = page_info.rows
        is_incomplete = (
            page_info.is_truncated
            or bool(page_info.page_error)
            or (
                page_info.pagination_complete is not True
                and limit > 0
                and len(rows) >= limit
            )
        )
        if not is_incomplete:
            if is_single_day:
                resume_pages.pop(start_s, None)
                if page_backoff is not None:
                    page_backoff.pop(start_s, None)
            return False, True, win_end, rows

        if is_single_day:
            next_page = page_info.next_page
            no_progress_error = bool(page_info.page_error) and (
                (page_info.pages_fetched is not None and page_info.pages_fetched == 0)
                or (next_page is not None and next_page <= start_page)
            )
            if next_page is not None and next_page >= 2:
                if next_page > start_page or start_s not in resume_pages:
                    resume_pages[start_s] = next_page
            logger.warning(
                "[DALTON_CNHK_PROBE] single-day filings window incomplete "
                "(len=%d, limit=%d, truncated=%s, start_page=%d, next_page=%s, page_error=%s) "
                "for %s on %s; recording in cnhk_probe_truncated_dates and leaving day unscanned.",
                len(rows),
                limit,
                page_info.is_truncated,
                start_page,
                next_page,
                page_info.page_error,
                norm_ticker,
                start_s,
            )
            if start_s not in truncated_dates:
                truncated_dates.append(start_s)
            if no_progress_error:
                if start_s not in failed_dates:
                    failed_dates.append(start_s)
                if page_backoff is not None:
                    _record_page_backoff(
                        page_backoff,
                        start_s,
                        start_page,
                        page_info.page_error or "page_error",
                        eff_now_utc,
                    )
                    return False, False, None, rows
                return True, False, None, rows
            if page_backoff is not None:
                page_backoff.pop(start_s, None)
            return False, False, None, rows

        # Multi-day query that failed on its very first page with zero rows: do not hammer with splits.
        if page_info.page_error and (
            (page_info.pages_fetched is not None and page_info.pages_fetched == 0)
            or not rows
        ):
            if start_s not in failed_dates:
                failed_dates.append(start_s)
            return True, False, None, []

        should_split = True

    if should_split:
        mid_days = (win_end - win_start).days // 2
        mid_date = win_start + timedelta(days=mid_days)
        now_for_split = clock()
        rem_for_split = deadline - now_for_split
        right_reserve_s = rem_for_split * CNHK_PROBE_NEW_DATES_BUDGET_RATIO
        if (
            right_reserve_s > min_usable_budget_s
            and (rem_for_split - right_reserve_s) > min_usable_budget_s
        ):
            left_deadline = now_for_split + (rem_for_split - right_reserve_s)
        else:
            left_deadline = deadline
        err_left, comp_left, end_left, left_rows = await _fetch_window_filings_recursive(
            cn_code=cn_code,
            norm_ticker=norm_ticker,
            win_start=win_start,
            win_end=mid_date,
            limit=limit,
            allow_network=allow_network,
            truncated_dates=truncated_dates,
            failed_dates=failed_dates,
            resume_pages=resume_pages,
            clock=clock,
            deadline=left_deadline,
            max_pages=max_pages,
            request_deadline_s=request_deadline_s,
            wall_clock=wall_clock,
            page_backoff=page_backoff,
            gap_dates=gap_dates,
            now_utc=eff_now_utc,
        )
        if not comp_left and (deadline - clock()) <= min_usable_budget_s:
            # Keep the parent window's rows too: they are real filings already fetched, and the
            # seen-hash dedupe downstream drops any overlap. The watermark still stops at end_left.
            return err_left, False, end_left, [*rows, *left_rows]

        err_right, comp_right, end_right, right_rows = await _fetch_window_filings_recursive(
            cn_code=cn_code,
            norm_ticker=norm_ticker,
            win_start=mid_date + timedelta(days=1),
            win_end=win_end,
            limit=limit,
            allow_network=allow_network,
            truncated_dates=truncated_dates,
            failed_dates=failed_dates,
            resume_pages=resume_pages,
            clock=clock,
            deadline=deadline,
            max_pages=max_pages,
            request_deadline_s=request_deadline_s,
            wall_clock=wall_clock,
            page_backoff=page_backoff,
            gap_dates=gap_dates,
            now_utc=eff_now_utc,
        )
        had_error = err_left or err_right
        keep_parent = had_error or (not comp_right and (deadline - clock()) <= min_usable_budget_s)
        combined_rows = [*rows, *left_rows, *right_rows] if keep_parent else [*left_rows, *right_rows]
        if not comp_left:
            # Left half had a gap (truncation, budget exhaustion, or failure); still return right
            # half's rows so newer filings are not starved, but hold contiguous watermark at end_left.
            return had_error, False, end_left, combined_rows
        if not comp_right:
            return had_error, False, (end_right if end_right is not None else mid_date), combined_rows

        return had_error, True, win_end, [*left_rows, *right_rows]

    return False, True, win_end, rows


async def probe_cnhk_filings(
    *,
    ticker: str,
    watch_state: dict[str, Any],
    workspace_id: Optional[str] = None,
    filings_override: Optional[Any] = None,
    allow_network: bool = True,
    today: Optional[date] = None,
    now: Optional[datetime] = None,
    limit: int = CNHK_FILINGS_QUERY_LIMIT,
    max_pages: Optional[int] = None,
    clock: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], float] = time.time,
    total_budget_s: float = CNHK_PROBE_TOTAL_BUDGET_S,
    request_deadline_s: float = CNHK_PROBE_REQUEST_DEADLINE_S,
) -> tuple[list[ProbeSignal], dict[str, Any]]:
    """Check CNINFO filings via researchdata bridge (`cn-hk` / `filings`) for A-share and HK tickers."""
    state = dict(watch_state or {})
    kind, cn_code = classify_cnhk_ticker(ticker)
    if kind not in ("cn", "hk") or not cn_code:
        return [], state

    state.pop("cnhk_probe_unsupported", None)
    norm_ticker = normalize_cn_ticker(ticker) if kind == "cn" else normalize_hk_ticker(ticker)

    if now is not None:
        et_today = now.astimezone(ET_TZ).date() if now.tzinfo is not None else now.date()
        now_utc = (
            now.astimezone(timezone.utc)
            if now.tzinfo is not None
            else now.replace(tzinfo=timezone.utc)
        )
    else:
        et_today = datetime.now(ET_TZ).date()
        now_utc = datetime.now(timezone.utc)

    end_date = min(today, et_today) if today is not None else et_today
    last_check_date = _parse_iso_date(
        state.get("last_cnhk_check_date") or state.get("last_cnhk_date")
    )
    raw_unresolved = state.get("cnhk_probe_unresolved_truncated_dates")
    prev_unresolved_dates: list[date] = []
    if isinstance(raw_unresolved, list):
        for raw_d in raw_unresolved:
            parsed = _parse_iso_date(raw_d)
            if parsed is not None and parsed not in prev_unresolved_dates:
                prev_unresolved_dates.append(parsed)

    raw_resume = state.get("cnhk_probe_resume_pages")
    working_resume_pages: dict[str, int] = {}
    if isinstance(raw_resume, dict):
        for raw_d, raw_p in raw_resume.items():
            parsed_d = _parse_iso_date(raw_d)
            parsed_p = _parse_positive_int(raw_p)
            if parsed_d is not None and parsed_p is not None and parsed_p >= 2:
                working_resume_pages[parsed_d.isoformat()] = parsed_p

    raw_page_bo = state.get("cnhk_probe_page_backoff")
    working_page_backoff: dict[str, dict[str, Any]] = {}
    if isinstance(raw_page_bo, dict):
        for raw_d, raw_entry in raw_page_bo.items():
            parsed_d = _parse_iso_date(raw_d)
            if parsed_d is not None and isinstance(raw_entry, dict):
                working_page_backoff[parsed_d.isoformat()] = dict(raw_entry)

    if last_check_date is not None:
        start_date = min(last_check_date, end_date)
    else:
        start_date = end_date - timedelta(days=DEFAULT_INITIAL_LOOKBACK_DAYS)
    eligible_unresolved = [d for d in prev_unresolved_dates if d <= end_date]
    if eligible_unresolved:
        start_date = min(start_date, min(eligible_unresolved))
    eligible_resume_dates = [
        d for ds in working_resume_pages if (d := _parse_iso_date(ds)) is not None and d <= end_date
    ]
    if eligible_resume_dates:
        start_date = min(start_date, min(eligible_resume_dates))
    eligible_page_bo_dates = [
        d for ds in working_page_backoff if (d := _parse_iso_date(ds)) is not None and d <= end_date
    ]
    if eligible_page_bo_dates:
        start_date = min(start_date, min(eligible_page_bo_dates))
    gap_dates_set: set[date] = set(eligible_unresolved) | set(eligible_resume_dates) | set(eligible_page_bo_dates)

    end_str = end_date.isoformat()
    truncated_dates: list[str] = []
    failed_dates: list[str] = []
    had_error = False
    is_complete = True
    completed_end_date: Optional[date] = end_date

    raw_data = filings_override if filings_override is not None else state.get("cnhk_filings_mock")
    if raw_data is not None:
        page_info = _extract_filings_page_info(raw_data)
        rows = page_info.rows
        if not page_info.is_ok:
            had_error = True
            is_complete = False
            completed_end_date = None
        else:
            is_incomplete = (
                page_info.is_truncated
                or bool(page_info.page_error)
                or (
                    page_info.pagination_complete is not True
                    and limit > 0
                    and len(rows) >= limit
                )
            )
            if is_incomplete:
                is_complete = False
                completed_end_date = None
                if end_str not in truncated_dates:
                    truncated_dates.append(end_str)
                cur_start = working_resume_pages.get(end_str, 1)
                if page_info.next_page is not None and page_info.next_page >= 2:
                    if page_info.next_page > cur_start or end_str not in working_resume_pages:
                        working_resume_pages[end_str] = page_info.next_page
                if page_info.page_error and (
                    (page_info.pages_fetched is not None and page_info.pages_fetched == 0)
                    or (page_info.next_page is not None and page_info.next_page <= cur_start)
                ):
                    _record_page_backoff(
                        working_page_backoff,
                        end_str,
                        cur_start,
                        page_info.page_error,
                        now_utc,
                    )
            else:
                working_resume_pages.pop(end_str, None)
                working_page_backoff.pop(end_str, None)
    else:
        if not allow_network:
            return [], state
        deadline = clock() + total_budget_s
        had_error, is_complete, completed_end_date, rows = await _fetch_window_filings_recursive(
            cn_code=cn_code,
            norm_ticker=norm_ticker,
            win_start=start_date,
            win_end=end_date,
            limit=limit,
            allow_network=allow_network,
            truncated_dates=truncated_dates,
            failed_dates=failed_dates,
            resume_pages=working_resume_pages,
            clock=clock,
            deadline=deadline,
            max_pages=max_pages,
            request_deadline_s=request_deadline_s,
            wall_clock=wall_clock,
            page_backoff=working_page_backoff,
            gap_dates=gap_dates_set,
            now_utc=now_utc,
        )

    # Pure total failure (no rows, no completed prefix, no truncated/resume/page-backoff progress):
    # keep existing watch_state untouched except marking cnhk_probe_degraded=True.
    if (
        had_error
        and not rows
        and completed_end_date is None
        and not truncated_dates
        and not working_resume_pages
        and not working_page_backoff
    ):
        state["cnhk_probe_degraded"] = True
        return [], state

    state["cnhk_probe_degraded"] = bool(had_error)
    resolved_until: Optional[date] = end_date if is_complete else completed_end_date
    next_unresolved: list[str] = []
    for d in prev_unresolved_dates:
        ds = d.isoformat()
        if (
            resolved_until is not None
            and start_date <= d <= resolved_until
            and ds not in truncated_dates
            and ds not in failed_dates
            and ds not in working_resume_pages
            and ds not in working_page_backoff
        ):
            continue
        if ds not in next_unresolved:
            next_unresolved.append(ds)
    for ds in truncated_dates:
        if ds not in next_unresolved:
            next_unresolved.append(ds)
    for ds in failed_dates:
        if ds not in next_unresolved:
            next_unresolved.append(ds)
    for ds in sorted(working_resume_pages):
        if ds not in next_unresolved:
            next_unresolved.append(ds)
    for ds in sorted(working_page_backoff):
        if ds not in next_unresolved:
            next_unresolved.append(ds)

    if not is_complete:
        state["cnhk_probe_partial"] = True
        if truncated_dates or failed_dates:
            logger.warning(
                "[DALTON_CNHK_PROBE] filings window incomplete for %s (%s..%s); "
                "truncated_dates=%s failed_dates=%s resume_pages=%s page_backoff=%s contiguous_end=%s, marking cnhk_probe_partial=True.",
                norm_ticker,
                start_date.isoformat(),
                end_str,
                truncated_dates,
                failed_dates,
                working_resume_pages,
                sorted(working_page_backoff.keys()),
                completed_end_date.isoformat() if completed_end_date else None,
            )
        else:
            logger.warning(
                "[DALTON_CNHK_PROBE] query budget (%.1fs) exhausted during window split for %s (%s..%s); "
                "contiguous_end=%s, marking cnhk_probe_partial=True.",
                total_budget_s,
                norm_ticker,
                start_date.isoformat(),
                end_str,
                completed_end_date.isoformat() if completed_end_date else None,
            )
        if completed_end_date is not None and (
            last_check_date is None or completed_end_date > last_check_date
        ):
            state["last_cnhk_check_date"] = completed_end_date.isoformat()
    else:
        state.pop("cnhk_probe_partial", None)
        state["last_cnhk_check_date"] = end_str
    if working_resume_pages:
        state["cnhk_probe_resume_pages"] = dict(sorted(working_resume_pages.items()))
        state["cnhk_probe_partial"] = True
    else:
        state.pop("cnhk_probe_resume_pages", None)
    if working_page_backoff:
        state["cnhk_probe_page_backoff"] = dict(sorted(working_page_backoff.items()))
        state["cnhk_probe_partial"] = True
    else:
        state.pop("cnhk_probe_page_backoff", None)
    if next_unresolved:
        state["cnhk_probe_unresolved_truncated_dates"] = next_unresolved
        state["cnhk_probe_partial"] = True
    else:
        state.pop("cnhk_probe_unresolved_truncated_dates", None)
    if truncated_dates:
        state["cnhk_probe_truncated_this_run"] = True
        prev_trunc = state.get("cnhk_probe_truncated_dates")
        existing_trunc = [str(x) for x in prev_trunc if x] if isinstance(prev_trunc, list) else []
        state["cnhk_probe_truncated_dates"] = list(dict.fromkeys([*existing_trunc, *truncated_dates]))
    else:
        state.pop("cnhk_probe_truncated_this_run", None)

    raw_seen = state.get("seen_cnhk_filings")
    existing_seen: list[str] = (
        [str(x) for x in raw_seen if x] if isinstance(raw_seen, list) else []
    )
    seen_set: set[str] = set(existing_seen)
    new_hashes: list[str] = []
    signals: list[ProbeSignal] = []

    for item in rows:
        f_date = str(item.get("date") or item.get("filing_date") or end_str).strip()[:10]
        title = str(item.get("title") or "").strip()
        category = str(item.get("category") or item.get("type") or "").strip()
        pdf_link = str(item.get("pdf_link") or item.get("url") or "").strip()
        if not title and not pdf_link:
            continue

        f_hash = compute_cnhk_filing_hash(f_date, title, pdf_link)
        if f_hash in seen_set:
            continue
        seen_set.add(f_hash)
        new_hashes.append(f_hash)

        prio = classify_cnhk_priority(title, category)
        payload: dict[str, Any] = {
            "kind": "filing",
            "source": "cninfo",
            "ticker": cn_code,
            "date": f_date,
            "title": title,
            "category": category,
            "pdf_link": pdf_link,
        }
        if kind == "hk":
            payload["market"] = "HK"
        signals.append(
            ProbeSignal(
                probe="cnhk",
                signal_key=f"filing:cninfo:{f_hash}",
                priority=prio,
                summary=f"{norm_ticker} 新巨潮公告（{prio}）（{f_date}）",
                payload=payload,
            )
        )

    merged_seen = list(dict.fromkeys([*new_hashes, *existing_seen]))
    state["seen_cnhk_filings"] = merged_seen[:MAX_SEEN_CNHK_FILINGS]
    return signals, state


probe_cnhk = probe_cnhk_filings
