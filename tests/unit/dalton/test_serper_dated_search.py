"""Dalton Serper ``web_search``: date-window mapping, news routing and registry wiring."""

from __future__ import annotations

from unittest.mock import create_autospec

import pytest

from src.dalton.web_search import serper_dated as serper_mod
from src.dalton.web_search.serper_dated import resolve_serper_tbs


def test_explicit_dates_map_to_custom_date_range() -> None:
    assert (
        resolve_serper_tbs(
            time_range="week", default_time_range=None, start_date="2026-03-02", end_date="2026-03-09"
        )
        == "cdr:1,cd_min:3/2/2026,cd_max:3/9/2026"
    )


def test_single_bound_uses_given_date_and_today_as_max(monkeypatch: pytest.MonkeyPatch) -> None:
    assert (
        resolve_serper_tbs(time_range=None, default_time_range=None, start_date=None, end_date="2026-01-05")
        == "cdr:1,cd_max:1/5/2026"
    )
    tbs = resolve_serper_tbs(
        time_range=None, default_time_range=None, start_date="2026-01-05", end_date=None
    )
    assert tbs is not None and tbs.startswith("cdr:1,cd_min:1/5/2026,cd_max:")


def test_time_range_words_and_letters_map_to_qdr() -> None:
    assert resolve_serper_tbs(time_range="month", default_time_range=None, start_date=None, end_date=None) == "qdr:m"
    assert resolve_serper_tbs(time_range="d", default_time_range=None, start_date=None, end_date=None) == "qdr:d"
    assert resolve_serper_tbs(time_range=None, default_time_range="w", start_date=None, end_date=None) == "qdr:w"
    assert resolve_serper_tbs(time_range=None, default_time_range=None, start_date=None, end_date=None) is None


def test_inverted_dates_raise() -> None:
    with pytest.raises(ValueError):
        resolve_serper_tbs(
            time_range=None, default_time_range=None, start_date="2026-03-09", end_date="2026-03-02"
        )


@pytest.mark.asyncio
async def test_payload_carries_tbs_and_news_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SERPER_API_KEY", "serper-key")

    async def _reply(method, url, **kwargs):
        return {"news": []} if url.endswith("/news") else {"organic": []}

    request_json = create_autospec(serper_mod.request_json, side_effect=_reply)
    monkeypatch.setattr(serper_mod, "request_json", request_json)

    tool = serper_mod.build_web_search_tool(max_results=5)
    await tool.ainvoke(
        {
            "query": "NVDA earnings",
            "start_date": "2026-03-02",
            "end_date": "2026-03-09",
            "time_range": "week",
            "search_type": "news",
        }
    )
    args, kwargs = request_json.call_args
    assert args[1] == "https://google.serper.dev/news"
    assert kwargs["json_body"]["tbs"] == "cdr:1,cd_min:3/2/2026,cd_max:3/9/2026"
    assert kwargs["json_body"]["num"] == 5

    await tool.ainvoke({"query": "NVDA", "time_range": "week", "topic": "news"})
    args, kwargs = request_json.call_args
    assert args[1] == "https://google.serper.dev/search"
    assert kwargs["json_body"]["tbs"] == "qdr:w"

    await tool.ainvoke({"query": "NVDA", "time_range": "h"})
    args, kwargs = request_json.call_args
    assert kwargs["json_body"]["tbs"] == "qdr:h"


@pytest.mark.asyncio
async def test_bad_date_returns_parameter_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SERPER_API_KEY", "serper-key")
    request_json = create_autospec(serper_mod.request_json, return_value={"organic": []})
    monkeypatch.setattr(serper_mod, "request_json", request_json)
    tool = serper_mod.build_web_search_tool()
    result = await tool.ainvoke({"query": "NVDA", "start_date": "2026/03/02"})
    assert "参数错误" in str(result)
    request_json.assert_not_called()


def test_serper_builder_resolves_to_dalton_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.tools.web.search import get_web_search_tool

    monkeypatch.setenv("SERPER_API_KEY", "serper-key")
    monkeypatch.setattr("src.tools.web.search.get_search_api", lambda: "serper")
    monkeypatch.setattr("src.config.tool_settings.get_search_api", lambda: "serper")
    tool = get_web_search_tool(max_search_results=3)
    assert tool.name == "WebSearch"
    props = tool.args_schema.model_json_schema()["properties"]
    assert {"start_date", "end_date", "topic", "time_range", "search_type"} <= set(props)
