"""Serper ``web_search`` with the same parameters as the Gemini Grounding tool.

Dalton skills call ``WebSearch(query, start_date=..., end_date=..., topic=..., time_range=...)``.
The upstream Serper tool only takes a recency letter, so this module maps explicit date
bounds to Google's custom date range (``tbs=cdr:1,cd_min:M/D/YYYY,cd_max:M/D/YYYY``) and
keeps the upstream ``search_type`` choice of the news endpoint, reusing the upstream result
formatting. ``topic`` is accepted and ignored, as in the Gemini tool, so skills written for it
keep searching the whole web.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Literal, Optional, Union

import httpx

from harness.agent.tools.turn_tool import turn_tool
from src.tools.utils.validation_utils import validate_date_format
from src.tools.web.providers._shared import (
    lazy,
    normalize_time_range,
    request_json,
    search_failed,
)
from src.tools.web.providers.serper import SerperAPI

logger = logging.getLogger(__name__)


def _cdr_date(value: str) -> str:
    d = date.fromisoformat(value)
    return f"{d.month}/{d.day}/{d.year}"


def resolve_serper_tbs(
    *,
    time_range: Optional[str],
    default_time_range: Optional[str],
    start_date: Optional[str],
    end_date: Optional[str],
) -> Optional[str]:
    """Return the Serper ``tbs`` value; explicit date bounds take precedence over ``time_range``."""
    validate_date_format(start_date)
    validate_date_format(end_date)
    if start_date or end_date:
        if start_date and end_date and start_date > end_date:
            raise ValueError("start_date must not be later than end_date")
        parts = ["cdr:1"]
        if start_date:
            parts.append(f"cd_min:{_cdr_date(start_date)}")
        today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        max_date = end_date or max(start_date or today_utc, today_utc)
        parts.append(f"cd_max:{_cdr_date(max_date)}")
        return ",".join(parts)
    effective = normalize_time_range(time_range or default_time_range, None, provider="Serper")
    return f"qdr:{effective}" if effective else None


class DaltonSerperAPI(SerperAPI):
    """``SerperAPI`` whose ``time_range`` argument is a full ``tbs`` value (``qdr:w``, ``cdr:1,...``)."""

    async def _make_request(
        self,
        query: str,
        search_type: Literal["search", "news"] = "search",
        num: int = 10,
        time_range: Optional[str] = None,
        gl: str = "us",
        hl: str = "en",
    ) -> dict:
        payload: Dict[str, Any] = {"q": query, "num": min(num, 100), "gl": gl, "hl": hl}
        if time_range:
            payload["tbs"] = time_range
        return await request_json(
            "POST",
            f"{self.base_url}/{search_type}",
            provider="Serper",
            headers={"X-API-KEY": self.api_key, "Content-Type": "application/json"},
            json_body=payload,
            timeout=30.0,
        )


def build_web_search_tool(
    max_results: int = 10,
    default_time_range: Optional[str] = None,
    verbose: bool = True,
    default_gl: str = "us",
    default_hl: str = "en",
    **_unused_kwargs: Any,
):
    """Build a per-request Serper ``web_search`` tool with date-window parameters."""
    _get_api_wrapper = lazy(DaltonSerperAPI)

    @turn_tool(response_format="content_and_artifact")
    async def web_search(
        query: str,
        search_type: Optional[Literal["general", "news"]] = "general",
        time_range: Optional[
            Literal["hour", "day", "week", "month", "year", "h", "d", "w", "m", "y"]
        ] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        topic: Optional[Literal["general", "news", "finance"]] = "general",
        geographic_location: Optional[str] = None,
        language: Optional[str] = None,
    ) -> tuple[Union[List[Dict[str, Any]], str], Dict[str, Any]]:
        """Search the web for current information, news, and facts.

        Use when you need to:
        - Find recent news or current events
        - Look up facts, statistics, or real-time data
        - Research topics beyond your knowledge cutoff
        - Verify or update information

        Args:
            query: Search query to look up. Pass dates via `start_date`/`end_date` rather than putting dates in `query`.
            search_type: 'general' (default) searches the web; 'news' searches news articles only.
            time_range: Recency filter - 'hour'/'h', 'day'/'d', 'week'/'w', 'month'/'m', 'year'/'y'.
                Ignored if start_date or end_date is provided.
            start_date: Earliest publication date (YYYY-MM-DD). Overrides time_range.
            end_date: Latest publication date (YYYY-MM-DD). Overrides time_range.
            topic: Accepted for compatibility and currently ignored; use `search_type` for news only.
            geographic_location: Country code (e.g., 'us', 'cn', 'uk')
            language: Language code (e.g., 'en', 'zh-cn')

        Returns:
            Ranked results as titles, snippets and URLs — not full page text.
        """
        _ = verbose, topic
        try:
            tbs = resolve_serper_tbs(
                time_range=time_range,
                default_time_range=default_time_range,
                start_date=start_date,
                end_date=end_date,
            )
        except ValueError as exc:
            error_message = f"Search failed: 参数错误 ({exc})"
            return error_message, {"error": error_message, "query": query}
        try:
            api = _get_api_wrapper()
            return await api.web_search(
                query=query,
                search_type="news" if search_type == "news" else "search",
                num=max_results,
                time_range=tbs,
                gl=geographic_location or default_gl,
                hl=language or default_hl,
            )
        except httpx.HTTPError as exc:
            logger.error("Serper search failed: %s", exc, exc_info=True)
            return search_failed(exc, query, quote_http_body=True)

    return web_search
