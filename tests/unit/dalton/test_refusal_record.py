import asyncio
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import create_autospec

import pytest
from langchain_core.messages import AIMessage

from src.dalton.database import provider_events
from src.dalton.middleware import refusal_fallback


@dataclass
class _Response:
    result: list[Any] = field(default_factory=list)


@pytest.mark.asyncio
async def test_exhausted_refusal_is_recorded_as_provider_event(monkeypatch: pytest.MonkeyPatch) -> None:
    record = create_autospec(provider_events.record_provider_event, return_value=1)
    monkeypatch.setattr(provider_events, "record_provider_event", record)
    refused = AIMessage(
        content="",
        response_metadata={"stop_reason": "refusal", "model_name": "claude-opus-5-5", "model_provider": "anthropic"},
    )
    config = {"configurable": {"thread_id": "t-1", "user_id": "u-1"}}

    out = refusal_fallback.handle_refusal_exhausted(
        _Response(result=[refused]), all_refused=True, max_retries=2, config=config
    )
    await asyncio.gather(*list(refusal_fallback._PENDING_RECORDS))

    assert out is not None
    record.assert_awaited_once_with(
        "anthropic",
        "refusal",
        user_id="u-1",
        model_key="claude-opus-5-5",
        detail={"thread_id": "t-1", "reason": "refusal", "attempts": 3},
    )
