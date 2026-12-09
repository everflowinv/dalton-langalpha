"""The Dalton methods of ``ModelResilienceMiddleware`` live in a mixin
(``src.dalton.llm.model_resilience_dalton``) but still look up the upstream
module's helpers at call time, so a patch on the upstream module applies."""

from __future__ import annotations

from unittest.mock import create_autospec

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage

import harness.agent.middleware.model_resilience as mr


class _Client:
    metadata: dict = {}


@pytest.mark.asyncio
async def test_a_patched_upstream_answering_applies_on_the_single_candidate_path(monkeypatch):
    spy = create_autospec(mr._answering, side_effect=mr._answering)
    monkeypatch.setattr(mr, "_answering", spy)
    client = _Client()
    mw = mr.ModelResilienceMiddleware(primary_name="primary", primary_client=client)

    async def handler(req: ModelRequest) -> ModelResponse:
        return ModelResponse(result=[AIMessage("ok")])

    answer, record = await mw._acall_single_candidate(
        request=ModelRequest(model=client, messages=[HumanMessage("hi")], state={"messages": []}),
        handler=handler,
        name="primary",
        client=client,
        index=1,
    )

    assert record is None and answer is not None
    spy.assert_called_once_with(1)


def test_a_patched_upstream_quota_redis_key_applies_to_the_quota_check(monkeypatch):
    spy = create_autospec(mr.quota_redis_key, return_value=None)
    monkeypatch.setattr(mr, "quota_redis_key", spy)
    client = _Client()
    mw = mr.ModelResilienceMiddleware(primary_name="primary", primary_client=client, user_id="u1")

    assert mw._quota_skipped("primary", client) is False
    spy.assert_called_with("primary", client, user_id="u1")
