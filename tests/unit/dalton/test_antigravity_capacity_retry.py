"""Tests for Antigravity 503 transient capacity backoff retry (lane 201)."""

from __future__ import annotations

import asyncio
import json
import time
from unittest.mock import create_autospec

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage

from ptc_agent.agent.middleware.model_resilience import (
    RESILIENCE_TRACE_ATTR,
    ModelResilienceMiddleware,
)
from ptc_agent.agent.middleware.runtime_context.turn import TURN_DEADLINE_KEY
from ptc_agent.agent.middleware.tool.empty_call_retry import (
    EmptyToolCallRetryMiddleware,
)
from src.dalton.llm.oauth_refresh import (
    OAuthRebuildSpec,
    tag_oauth_client,
    token_digest,
)
from src.dalton.llm.providers.antigravity.client import (
    AntigravityApiError,
    ChatAntigravity,
    antigravity_quota_reset_seconds,
    is_antigravity_capacity_error,
)
from src.dalton.llm.providers.xai_grok.client import mark_xai_exception
from src.llms.error_classification import (
    is_mid_stream_error,
    is_retryable_error,
    quota_exhaustion_seconds,
)
from src.llms.extension.openrouter import OpenRouterStreamError
from src.server.services.llm import clients as llm_clients

CAPACITY_503_MSG = (
    "Antigravity API error 503: No capacity available for model "
    "gemini-4-neon-high on the server"
)
CAPACITY_503_BODY = json.dumps(
    {
        "error": {
            "code": 503,
            "message": "No capacity available for model gemini-4-neon-high on the server",
            "status": "UNAVAILABLE",
            "details": [
                {
                    "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                    "reason": "MODEL_CAPACITY_EXHAUSTED",
                    "metadata": {"retryable": "true"},
                }
            ],
        }
    }
)
UNAVAILABLE_ONLY_503_BODY = json.dumps(
    {
        "error": {
            "code": 503,
            "message": "The service is temporarily busy. Please try again later.",
            "status": "UNAVAILABLE",
        }
    }
)
QUOTA_429_MSG = (
    "Antigravity API error 429: Individual quota reached. Please upgrade "
    "your subscription to increase your limits. Resets in 6h49m18s."
)


def _make_antigravity_double(
    model_name: str = "gemini-4-neon-high-oauth",
    *,
    billing_type: str | None = "oauth",
):
    client = create_autospec(ChatAntigravity, instance=True)
    client.model = model_name
    client.metadata = {"manifest_model": model_name}
    if billing_type is not None:
        client.metadata["billing_type"] = billing_type
    client.profile = None
    return client


def _make_request(client) -> ModelRequest:
    return ModelRequest(
        model=client,
        messages=[HumanMessage("hello")],
        state={"messages": []},
    )


@pytest.fixture
def events(monkeypatch):
    from langgraph._internal._constants import CONFIG_KEY_SEND
    from langgraph.constants import CONF

    captured: list[dict] = []
    monkeypatch.setattr("langgraph.config.get_stream_writer", lambda: captured.append)
    monkeypatch.setattr("langgraph.graph.ui.get_stream_writer", lambda: captured.append)
    monkeypatch.setattr(
        "langgraph.graph.ui.get_config",
        lambda: {CONF: {CONFIG_KEY_SEND: lambda writes: None}},
    )
    return captured


class TestAntigravityCapacityClassification:
    def test_503_no_capacity_is_retryable_and_not_quota(self):
        exc = AntigravityApiError(CAPACITY_503_MSG, status=503, body=CAPACITY_503_BODY)
        assert is_antigravity_capacity_error(exc) is True
        assert is_retryable_error(exc) is True
        assert antigravity_quota_reset_seconds(exc) is None
        assert quota_exhaustion_seconds(exc) is None

    def test_503_unavailable_body_without_no_capacity_phrase_is_retryable(self):
        exc = AntigravityApiError(
            "Antigravity API error 503: The service is temporarily busy.",
            status=503,
            body=UNAVAILABLE_ONLY_503_BODY,
        )
        assert is_antigravity_capacity_error(exc) is True
        assert is_retryable_error(exc) is True

    def test_mid_stream_503_is_not_retryable(self):
        exc = AntigravityApiError(
            CAPACITY_503_MSG,
            status=503,
            body=CAPACITY_503_BODY,
            mid_stream=True,
        )
        assert is_antigravity_capacity_error(exc) is True
        assert is_mid_stream_error(exc) is True
        assert is_retryable_error(exc) is False

    def test_429_quota_exhaustion_is_unchanged(self):
        exc = AntigravityApiError(QUOTA_429_MSG, status=429, body=QUOTA_429_MSG)
        assert is_antigravity_capacity_error(exc) is False
        expected = 6 * 3600 + 49 * 60 + 18
        assert antigravity_quota_reset_seconds(exc) == expected
        assert quota_exhaustion_seconds(exc) == expected


class TestAntigravityCapacityRetry:
    @pytest.mark.asyncio
    async def test_503_no_capacity_retries_with_backoff_then_succeeds(
        self, events, monkeypatch
    ):
        sleeps: list[float] = []

        async def _fake_sleep(delay: float, *args, **kwargs):
            sleeps.append(delay)

        sleep_spy = create_autospec(asyncio.sleep, side_effect=_fake_sleep)
        monkeypatch.setattr(asyncio, "sleep", sleep_spy)

        primary = _make_antigravity_double()
        mw = ModelResilienceMiddleware(
            primary_name="gemini-4-neon-high-oauth",
            primary_client=primary,
            max_retries=3,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
        )

        called_models: list[object] = []
        ok_resp = ModelResponse(result=[AIMessage("recovered")])

        async def handler(req: ModelRequest) -> ModelResponse:
            called_models.append(req.model)
            if len(called_models) == 1:
                raise AntigravityApiError(
                    CAPACITY_503_MSG, status=503, body=CAPACITY_503_BODY
                )
            if len(called_models) == 2:
                raise AntigravityApiError(
                    "Antigravity API error 503: busy",
                    status=503,
                    body=UNAVAILABLE_ONLY_503_BODY,
                )
            return ok_resp

        result = await mw.awrap_model_call(_make_request(primary), handler)

        assert result is ok_resp
        assert called_models == [primary, primary, primary]
        assert sleeps == [5.0, 15.0]
        retry_events = [e for e in events if e.get("type") == "model_retry"]
        assert len(retry_events) == 2
        assert [e["attempt"] for e in retry_events] == [1, 2]
        assert [e["max_retries"] for e in retry_events] == [3, 3]
        assert [e["status_code"] for e in retry_events] == [503, 503]
        assert [e["delay_seconds"] for e in retry_events] == [5.0, 15.0]

    @pytest.mark.asyncio
    async def test_503_exhaustion_raises_original_error_within_60s_total(
        self, events, monkeypatch
    ):
        sleeps: list[float] = []

        async def _fake_sleep(delay: float, *args, **kwargs):
            sleeps.append(delay)

        monkeypatch.setattr(asyncio, "sleep", create_autospec(asyncio.sleep, side_effect=_fake_sleep))

        primary = _make_antigravity_double()
        mw = ModelResilienceMiddleware(
            primary_name="gemini-4-neon-high-oauth",
            primary_client=primary,
            max_retries=3,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
        )

        last_exc: AntigravityApiError | None = None
        calls = 0

        async def handler(req: ModelRequest) -> ModelResponse:
            nonlocal calls, last_exc
            calls += 1
            last_exc = AntigravityApiError(
                CAPACITY_503_MSG, status=503, body=CAPACITY_503_BODY
            )
            raise last_exc

        with pytest.raises(AntigravityApiError, match="No capacity available") as exc_info:
            await mw.awrap_model_call(_make_request(primary), handler)

        assert exc_info.value is last_exc
        assert calls == 4
        assert sleeps == [5.0, 15.0, 30.0]
        assert sum(sleeps) <= 60.0
        trace = getattr(exc_info.value, RESILIENCE_TRACE_ATTR)
        assert trace["model"] == "gemini-4-neon-high-oauth"
        assert len(trace["attempted_models"]) == 1
        assert trace["attempted_models"][0]["attempts"] == 4
        assert trace["attempted_models"][0]["status_code"] == 503

        # With jitter enabled, total wait across 3 retries also stays <= 60s.
        mw_jitter = ModelResilienceMiddleware(
            primary_name="gemini-4-neon-high-oauth",
            primary_client=primary,
            max_retries=3,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=True,
        )
        for _ in range(50):
            total = sum(
                mw_jitter._calculate_delay(i, capacity_backoff=True) for i in range(3)
            )
            assert total <= 60.0

    @pytest.mark.asyncio
    async def test_503_after_output_emitted_does_not_retry(self, events, monkeypatch):
        sleep_spy = create_autospec(asyncio.sleep)
        monkeypatch.setattr(asyncio, "sleep", sleep_spy)

        primary = _make_antigravity_double()
        mw = ModelResilienceMiddleware(
            primary_name="gemini-4-neon-high-oauth",
            primary_client=primary,
            max_retries=3,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
        )
        mid_exc = AntigravityApiError(
            CAPACITY_503_MSG,
            status=503,
            body=CAPACITY_503_BODY,
            mid_stream=True,
        )
        calls = 0

        async def handler(req: ModelRequest) -> ModelResponse:
            nonlocal calls
            calls += 1
            raise mid_exc

        with pytest.raises(AntigravityApiError) as exc_info:
            await mw.awrap_model_call(_make_request(primary), handler)

        assert exc_info.value is mid_exc
        assert calls == 1
        sleep_spy.assert_not_called()
        assert [e for e in events if e.get("type") == "model_retry"] == []

    @pytest.mark.asyncio
    async def test_chat_antigravity_astream_marks_mid_stream_503_and_blocks_retry(
        self, events, monkeypatch
    ):
        sleep_spy = create_autospec(asyncio.sleep)
        monkeypatch.setattr(asyncio, "sleep", sleep_spy)

        client = ChatAntigravity(model="gemini-4-neon-high", api_key="test-token")

        async def _fake_astream_raw(_payload):
            yield {
                "response": {
                    "candidates": [
                        {"content": {"parts": [{"text": "partial answer"}]}}
                    ]
                }
            }
            yield {
                "error": {
                    "code": 503,
                    "status": "UNAVAILABLE",
                    "message": "No capacity available for model gemini-4-neon-high on the server",
                }
            }

        monkeypatch.setattr(client, "_astream_raw", _fake_astream_raw)

        mw = ModelResilienceMiddleware(
            primary_name="gemini-4-neon-high-oauth",
            primary_client=client,
            max_retries=3,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
        )
        calls = 0
        yielded_text: list[str] = []

        async def handler(req: ModelRequest) -> ModelResponse:
            nonlocal calls
            calls += 1
            async for gen in req.model._astream(req.messages):
                if gen.message.content:
                    yielded_text.append(str(gen.message.content))
            return ModelResponse(result=[AIMessage("".join(yielded_text))])

        with pytest.raises(AntigravityApiError) as exc_info:
            await mw.awrap_model_call(_make_request(client), handler)

        assert yielded_text == ["partial answer"]
        assert exc_info.value.mid_stream is True
        assert calls == 1
        sleep_spy.assert_not_called()

    @pytest.mark.asyncio
    async def test_chat_antigravity_astream_first_frame_503_still_retries(
        self, events, monkeypatch
    ):
        sleeps: list[float] = []

        async def _fake_sleep(delay: float, *args, **kwargs):
            sleeps.append(delay)

        monkeypatch.setattr(asyncio, "sleep", create_autospec(asyncio.sleep, side_effect=_fake_sleep))

        client = ChatAntigravity(model="gemini-4-neon-high", api_key="test-token")
        attempt = 0

        async def _fake_astream_raw(_payload):
            nonlocal attempt
            attempt += 1
            if attempt == 1:
                yield {
                    "error": {
                        "code": 503,
                        "status": "UNAVAILABLE",
                        "message": "No capacity available for model gemini-4-neon-high on the server",
                    }
                }
                return
            yield {
                "response": {
                    "candidates": [
                        {
                            "content": {"parts": [{"text": "ok after retry"}]},
                            "finishReason": "STOP",
                        }
                    ]
                }
            }

        monkeypatch.setattr(client, "_astream_raw", _fake_astream_raw)

        mw = ModelResilienceMiddleware(
            primary_name="gemini-4-neon-high-oauth",
            primary_client=client,
            max_retries=3,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
        )

        async def handler(req: ModelRequest) -> ModelResponse:
            parts: list[str] = []
            async for gen in req.model._astream(req.messages):
                if gen.message.content:
                    parts.append(str(gen.message.content))
            return ModelResponse(result=[AIMessage("".join(parts))])

        result = await mw.awrap_model_call(_make_request(client), handler)
        assert result.result[0].content == "ok after retry"
        assert attempt == 2
        assert sleeps == [5.0]

    @pytest.mark.asyncio
    async def test_429_quota_exhaustion_still_benches_without_retry(
        self, events, monkeypatch
    ):
        sleep_spy = create_autospec(asyncio.sleep)
        monkeypatch.setattr(asyncio, "sleep", sleep_spy)

        primary = _make_antigravity_double()
        mw = ModelResilienceMiddleware(
            primary_name="gemini-4-neon-high-oauth",
            primary_client=primary,
            max_retries=3,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
        )
        calls = 0

        async def handler(req: ModelRequest) -> ModelResponse:
            nonlocal calls
            calls += 1
            raise AntigravityApiError(QUOTA_429_MSG, status=429, body=QUOTA_429_MSG)

        with pytest.raises(AntigravityApiError, match="Individual quota reached"):
            await mw.awrap_model_call(_make_request(primary), handler)

        assert calls == 1
        sleep_spy.assert_not_called()

        # Second call in the same run skips the benched primary without invoking handler.
        with pytest.raises(Exception):
            await mw.awrap_model_call(_make_request(primary), handler)
        assert calls == 1

    @pytest.mark.asyncio
    async def test_never_switches_to_another_model_during_or_after_503_retries(
        self, events, monkeypatch
    ):
        sleeps: list[float] = []

        async def _fake_sleep(delay: float, *args, **kwargs):
            sleeps.append(delay)

        monkeypatch.setattr(asyncio, "sleep", create_autospec(asyncio.sleep, side_effect=_fake_sleep))

        # Even if billing_type is omitted and a fallback model is configured,
        # Antigravity 503 capacity errors must NEVER switch to another model.
        primary = _make_antigravity_double("gemini-4-neon-high-oauth", billing_type=None)
        fallback = _make_antigravity_double("claude-sonnet-fallback", billing_type=None)
        mw = ModelResilienceMiddleware(
            primary_name="gemini-4-neon-high-oauth",
            primary_client=primary,
            fallbacks=[("claude-sonnet-fallback", fallback)],
            max_retries=3,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
        )
        called_models: list[object] = []

        async def handler(req: ModelRequest) -> ModelResponse:
            called_models.append(req.model)
            raise AntigravityApiError(
                CAPACITY_503_MSG, status=503, body=CAPACITY_503_BODY
            )

        with pytest.raises(AntigravityApiError, match="No capacity available"):
            await mw.awrap_model_call(_make_request(primary), handler)

        assert called_models == [primary, primary, primary, primary]
        assert fallback not in called_models
        assert sleeps == [5.0, 15.0, 30.0]
        assert [e for e in events if e.get("name") == "model_fallback"] == []

    @pytest.mark.asyncio
    async def test_user_cancellation_stops_retry_immediately(self, events, monkeypatch):
        entered_sleep = asyncio.Event()

        async def _blocking_sleep(_delay: float, *args, **kwargs):
            entered_sleep.set()
            await asyncio.Future()

        monkeypatch.setattr(
            asyncio, "sleep", create_autospec(asyncio.sleep, side_effect=_blocking_sleep)
        )

        primary = _make_antigravity_double()
        mw = ModelResilienceMiddleware(
            primary_name="gemini-4-neon-high-oauth",
            primary_client=primary,
            max_retries=3,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
        )
        calls = 0

        async def handler(req: ModelRequest) -> ModelResponse:
            nonlocal calls
            calls += 1
            raise AntigravityApiError(
                CAPACITY_503_MSG, status=503, body=CAPACITY_503_BODY
            )

        task = asyncio.create_task(mw.awrap_model_call(_make_request(primary), handler))
        await entered_sleep.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert calls == 1

    @pytest.mark.asyncio
    async def test_turn_deadline_stops_retry_immediately(self, events, monkeypatch):
        sleep_spy = create_autospec(asyncio.sleep)
        monkeypatch.setattr(asyncio, "sleep", sleep_spy)
        # Only 2s remaining before turn deadline; first capacity backoff is 5s -> stop immediately.
        monkeypatch.setattr(
            "langgraph.config.get_config",
            lambda: {"configurable": {TURN_DEADLINE_KEY: time.time() + 2.0}},
        )

        primary = _make_antigravity_double()
        mw = ModelResilienceMiddleware(
            primary_name="gemini-4-neon-high-oauth",
            primary_client=primary,
            max_retries=3,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
        )
        calls = 0

        async def handler(req: ModelRequest) -> ModelResponse:
            nonlocal calls
            calls += 1
            raise AntigravityApiError(
                CAPACITY_503_MSG, status=503, body=CAPACITY_503_BODY
            )

        with pytest.raises(AntigravityApiError, match="No capacity available"):
            await mw.awrap_model_call(_make_request(primary), handler)

        assert calls == 1
        sleep_spy.assert_not_called()
        assert [e for e in events if e.get("type") == "model_retry"] == []

    @pytest.mark.asyncio
    async def test_turn_time_limit_error_stops_retry_immediately(self, events, monkeypatch):
        from langgraph.errors import NodeCancelledError, NodeTimeoutError

        sleeps: list[float] = []

        async def _fake_sleep(delay: float, *args, **kwargs):
            sleeps.append(delay)

        monkeypatch.setattr(
            asyncio, "sleep", create_autospec(asyncio.sleep, side_effect=_fake_sleep)
        )

        primary = _make_antigravity_double()
        mw = ModelResilienceMiddleware(
            primary_name="gemini-4-neon-high-oauth",
            primary_client=primary,
            max_retries=3,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
        )

        class TurnTimeLimitError(asyncio.TimeoutError):
            pass

        for exc in (
            NodeCancelledError("model"),
            NodeTimeoutError("model", 60.0, kind="run", run_timeout=60.0),
            TurnTimeLimitError("stopped"),
        ):
            sleeps.clear()
            calls = 0

            async def handler(req: ModelRequest, _exc=exc) -> ModelResponse:
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise AntigravityApiError(
                        CAPACITY_503_MSG, status=503, body=CAPACITY_503_BODY
                    )
                raise _exc

            with pytest.raises(type(exc)):
                await mw.awrap_model_call(_make_request(primary), handler)
            assert calls == 2
            assert sleeps == [5.0]

    @pytest.mark.asyncio
    async def test_openrouter_mid_stream_502_still_retries_in_place(
        self, events, monkeypatch
    ):
        sleeps: list[float] = []

        async def _fake_sleep(delay: float, *args, **kwargs):
            sleeps.append(delay)

        monkeypatch.setattr(
            asyncio, "sleep", create_autospec(asyncio.sleep, side_effect=_fake_sleep)
        )

        primary = create_autospec(BaseChatModel, instance=True)
        primary.model = "openrouter/test-model"
        primary.metadata = {"manifest_model": "openrouter/test-model"}
        primary.profile = None

        mw = ModelResilienceMiddleware(
            primary_name="openrouter/test-model",
            primary_client=primary,
            max_retries=3,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
        )
        ok_resp = ModelResponse(result=[AIMessage("recovered")])
        calls = 0

        async def handler(req: ModelRequest) -> ModelResponse:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OpenRouterStreamError(
                    "OpenRouter upstream error 502: Bad Gateway",
                    status_code=502,
                    mid_stream=True,
                )
            return ok_resp

        result = await mw.awrap_model_call(_make_request(primary), handler)
        assert result is ok_resp
        assert calls == 2
        assert sleeps == [1.0]

    @pytest.mark.asyncio
    async def test_grok_mid_stream_502_still_retries_in_place(
        self, events, monkeypatch
    ):
        sleeps: list[float] = []

        async def _fake_sleep(delay: float, *args, **kwargs):
            sleeps.append(delay)

        monkeypatch.setattr(
            asyncio, "sleep", create_autospec(asyncio.sleep, side_effect=_fake_sleep)
        )

        primary = create_autospec(BaseChatModel, instance=True)
        primary.model = "grok-4-oauth"
        primary.metadata = {"manifest_model": "grok-4-oauth", "billing_type": "oauth"}
        primary.profile = None

        mw = ModelResilienceMiddleware(
            primary_name="grok-4-oauth",
            primary_client=primary,
            max_retries=3,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
        )
        ok_resp = ModelResponse(result=[AIMessage("recovered")])
        calls = 0

        class _GrokHttp502(RuntimeError):
            def __init__(self, msg: str):
                super().__init__(msg)
                self.status_code = 502

        async def handler(req: ModelRequest) -> ModelResponse:
            nonlocal calls
            calls += 1
            if calls == 1:
                exc = mark_xai_exception(
                    _GrokHttp502("Error code: 502 - Bad Gateway"),
                    stream_started=True,
                    chunks_received=2,
                )
                raise exc
            return ok_resp

        result = await mw.awrap_model_call(_make_request(primary), handler)
        assert result is ok_resp
        assert calls == 2
        assert sleeps == [1.0]

    @pytest.mark.asyncio
    async def test_max_tokens_continuation_pre_chunk_503_does_not_retry(
        self, events, monkeypatch
    ):
        sleeps: list[float] = []

        async def _fake_sleep(delay: float, *args, **kwargs):
            sleeps.append(delay)

        monkeypatch.setattr(
            asyncio, "sleep", create_autospec(asyncio.sleep, side_effect=_fake_sleep)
        )

        client = ChatAntigravity(model="gemini-4-neon-high", api_key="test-token")
        stream_calls = 0

        async def _fake_astream_raw(_payload):
            nonlocal stream_calls
            stream_calls += 1
            if stream_calls == 1:
                yield {
                    "response": {
                        "candidates": [
                            {
                                "content": {"parts": [{"text": "first half of answer"}]},
                                "finishReason": "MAX_TOKENS",
                            }
                        ]
                    }
                }
                return
            if stream_calls == 2:
                # Continuation request hits 503 before emitting any output chunk.
                yield {
                    "error": {
                        "code": 503,
                        "status": "UNAVAILABLE",
                        "message": "No capacity available for model gemini-4-neon-high on the server",
                    }
                }
                return
            if stream_calls == 3:
                # Subsequent model node execution hits pre-output 503 and should retry normally.
                yield {
                    "error": {
                        "code": 503,
                        "status": "UNAVAILABLE",
                        "message": "No capacity available for model gemini-4-neon-high on the server",
                    }
                }
                return
            yield {
                "response": {
                    "candidates": [
                        {
                            "content": {"parts": [{"text": "next node recovered"}]},
                            "finishReason": "STOP",
                        }
                    ]
                }
            }

        monkeypatch.setattr(client, "_astream_raw", _fake_astream_raw)

        resilience = ModelResilienceMiddleware(
            primary_name="gemini-4-neon-high-oauth",
            primary_client=client,
            max_retries=3,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
        )
        empty_retry = EmptyToolCallRetryMiddleware(max_retries=2)

        async def inner_handler(req: ModelRequest) -> ModelResponse:
            chunks = []
            async for gen in req.model._astream(req.messages):
                chunks.append(gen.message)
            return ModelResponse(result=[req.model._final_message(chunks)])

        async def outer_handler(req: ModelRequest) -> ModelResponse:
            return await empty_retry.awrap_model_call(req, inner_handler)

        with pytest.raises(AntigravityApiError, match="No capacity available") as exc_info:
            await resilience.awrap_model_call(_make_request(client), outer_handler)

        assert exc_info.value.status == 503
        assert stream_calls == 2
        assert sleeps == []
        assert [e for e in events if e.get("type") == "model_retry"] == []

        # Next model node execution starts with clean output state and still retries pre-output 503.
        result = await resilience.awrap_model_call(_make_request(client), outer_handler)
        assert result.result[0].content == "next node recovered"
        assert stream_calls == 4
        assert sleeps == [5.0]

    @pytest.mark.asyncio
    async def test_max_tokens_continuation_mocked_handler_pre_chunk_503_does_not_retry(
        self, events, monkeypatch
    ):
        sleep_spy = create_autospec(asyncio.sleep)
        monkeypatch.setattr(asyncio, "sleep", sleep_spy)

        primary = _make_antigravity_double()
        resilience = ModelResilienceMiddleware(
            primary_name="gemini-4-neon-high-oauth",
            primary_client=primary,
            max_retries=3,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
        )
        empty_retry = EmptyToolCallRetryMiddleware(max_retries=2)
        calls = 0
        continuation_exc = AntigravityApiError(
            CAPACITY_503_MSG, status=503, body=CAPACITY_503_BODY, mid_stream=False
        )

        async def inner_handler(req: ModelRequest) -> ModelResponse:
            nonlocal calls
            calls += 1
            if calls == 1:
                return ModelResponse(
                    result=[
                        AIMessage(
                            "partial output before cap",
                            response_metadata={"finish_reason": "MAX_TOKENS"},
                        )
                    ]
                )
            raise continuation_exc

        async def outer_handler(req: ModelRequest) -> ModelResponse:
            return await empty_retry.awrap_model_call(req, inner_handler)

        with pytest.raises(AntigravityApiError) as exc_info:
            await resilience.awrap_model_call(_make_request(primary), outer_handler)

        assert exc_info.value is continuation_exc
        assert calls == 2
        sleep_spy.assert_not_called()

    @pytest.mark.asyncio
    async def test_capacity_503_wait_is_cumulative_across_oauth_401_refresh(
        self, events, monkeypatch
    ):
        sleeps: list[float] = []

        async def _fake_sleep(delay: float, *args, **kwargs):
            sleeps.append(delay)

        monkeypatch.setattr(
            asyncio, "sleep", create_autospec(asyncio.sleep, side_effect=_fake_sleep)
        )

        def _tagged(token: str):
            client = _make_antigravity_double()
            client.api_key = token
            return tag_oauth_client(
                client,
                OAuthRebuildSpec(
                    user_id="u1",
                    model_name="gemini-4-neon-high-oauth",
                    provider="antigravity-oauth",
                    token_digest=token_digest(token),
                ),
            )

        primary = _tagged("t0")
        refreshed = _tagged("t1")

        async def _resolve(
            user_id,
            model_name,
            reasoning_effort=None,
            service_tier=None,
            cache_key=None,
            custom_entry=None,
        ):
            return refreshed

        resolve_spy = create_autospec(
            llm_clients.resolve_oauth_llm_client, side_effect=_resolve
        )
        monkeypatch.setattr(llm_clients, "resolve_oauth_llm_client", resolve_spy)

        mw = ModelResilienceMiddleware(
            primary_name="gemini-4-neon-high-oauth",
            primary_client=primary,
            max_retries=3,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
        )

        calls = 0
        last_exc: AntigravityApiError | None = None

        async def handler(req: ModelRequest) -> ModelResponse:
            nonlocal calls, last_exc
            calls += 1
            if calls == 4:
                raise AntigravityApiError("Antigravity API error 401: expired", status=401)
            last_exc = AntigravityApiError(
                CAPACITY_503_MSG, status=503, body=CAPACITY_503_BODY
            )
            raise last_exc

        with pytest.raises(AntigravityApiError) as exc_info:
            await mw.awrap_model_call(_make_request(primary), handler)

        assert exc_info.value is last_exc
        # Before 401: 5 + 15 + 30 = 50s. After 401 refresh: only 10s remains -> 5s fits (total 55s),
        # next 15s would push total to 70s > 60s so retrying stops immediately.
        assert sleeps == [5.0, 15.0, 30.0, 5.0]
        assert sum(sleeps) <= 60.0
        assert calls == 6
        resolve_spy.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_single_candidate_capacity_503_wait_is_cumulative_across_oauth_401_refresh(
        self, events, monkeypatch
    ):
        sleeps: list[float] = []

        async def _fake_sleep(delay: float, *args, **kwargs):
            sleeps.append(delay)

        monkeypatch.setattr(
            asyncio, "sleep", create_autospec(asyncio.sleep, side_effect=_fake_sleep)
        )

        def _tagged(token: str):
            client = _make_antigravity_double()
            client.api_key = token
            return tag_oauth_client(
                client,
                OAuthRebuildSpec(
                    user_id="u1",
                    model_name="gemini-4-neon-high-oauth",
                    provider="antigravity-oauth",
                    token_digest=token_digest(token),
                ),
            )

        cand = _tagged("t0")
        refreshed = _tagged("t1")

        async def _resolve(
            user_id,
            model_name,
            reasoning_effort=None,
            service_tier=None,
            cache_key=None,
            custom_entry=None,
        ):
            return refreshed

        monkeypatch.setattr(
            llm_clients,
            "resolve_oauth_llm_client",
            create_autospec(llm_clients.resolve_oauth_llm_client, side_effect=_resolve),
        )

        mw = ModelResilienceMiddleware(
            primary_name="gemini-4-neon-high-oauth",
            primary_client=cand,
            max_retries=3,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
        )

        calls = 0

        async def handler(req: ModelRequest) -> ModelResponse:
            nonlocal calls
            calls += 1
            if calls == 3:
                raise AntigravityApiError("Antigravity API error 401: expired", status=401)
            raise AntigravityApiError(
                CAPACITY_503_MSG, status=503, body=CAPACITY_503_BODY
            )

        ans, rec = await mw._acall_single_candidate(
            request=_make_request(cand),
            handler=handler,
            name="gemini-4-neon-high-oauth",
            client=cand,
            index=1,
        )

        assert ans is None
        assert rec is not None and rec.status_code == 503
        # Before 401: 5 + 15 = 20s. After 401: 5 + 15 = 40s; next 30s would exceed 60s.
        assert sleeps == [5.0, 15.0, 5.0, 15.0]
        assert sum(sleeps) <= 60.0
        assert calls == 6

    @pytest.mark.asyncio
    async def test_turn_deadline_only_applies_to_antigravity_capacity_503_across_all_paths(
        self, events, monkeypatch
    ):
        async_sleeps: list[float] = []
        sync_sleeps: list[float] = []

        async def _fake_async_sleep(delay: float, *args, **kwargs):
            async_sleeps.append(delay)

        def _fake_sync_sleep(delay: float):
            sync_sleeps.append(delay)

        monkeypatch.setattr(
            asyncio, "sleep", create_autospec(asyncio.sleep, side_effect=_fake_async_sleep)
        )
        monkeypatch.setattr(
            time, "sleep", create_autospec(time.sleep, side_effect=_fake_sync_sleep)
        )
        # Only 0.5s remaining before turn deadline (less than both initial_delay=1.0 and 5.0).
        monkeypatch.setattr(
            "langgraph.config.get_config",
            lambda: {"configurable": {TURN_DEADLINE_KEY: time.time() + 0.5}},
        )

        generic = create_autospec(BaseChatModel, instance=True)
        generic.model = "openrouter/test-model"
        generic.metadata = {"manifest_model": "openrouter/test-model"}
        generic.profile = None

        mw_generic = ModelResilienceMiddleware(
            primary_name="openrouter/test-model",
            primary_client=generic,
            max_retries=2,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
        )
        ok_resp = ModelResponse(result=[AIMessage("ok")])

        # 1) Async main path: non-Antigravity 502 ignores the Antigravity deadline guard and retries.
        calls = 0

        async def async_502_handler(req: ModelRequest) -> ModelResponse:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OpenRouterStreamError("502 Bad Gateway", status_code=502)
            return ok_resp

        assert await mw_generic.awrap_model_call(_make_request(generic), async_502_handler) is ok_resp
        assert async_sleeps == [1.0]

        # 2) Sync path: non-Antigravity 502 still retries.
        calls = 0

        def sync_502_handler(req: ModelRequest) -> ModelResponse:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OpenRouterStreamError("502 Bad Gateway", status_code=502)
            return ok_resp

        assert mw_generic.wrap_model_call(_make_request(generic), sync_502_handler) is ok_resp
        assert sync_sleeps == [1.0]

        # 3) Single-candidate path: non-Antigravity 502 still retries.
        async_sleeps.clear()
        calls = 0
        ans, rec = await mw_generic._acall_single_candidate(
            request=_make_request(generic),
            handler=async_502_handler,
            name="openrouter/test-model",
            client=generic,
            index=1,
        )
        assert ans is ok_resp
        assert rec is None
        assert async_sleeps == [1.0]

        # Meanwhile Antigravity capacity 503 still respects turn deadline on sync and single-candidate paths.
        ag = _make_antigravity_double()
        mw_ag = ModelResilienceMiddleware(
            primary_name="gemini-4-neon-high-oauth",
            primary_client=ag,
            max_retries=3,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
        )
        sync_sleeps.clear()
        async_sleeps.clear()

        ag_sync_calls = 0

        def sync_ag_503(req: ModelRequest) -> ModelResponse:
            nonlocal ag_sync_calls
            ag_sync_calls += 1
            raise AntigravityApiError(
                CAPACITY_503_MSG, status=503, body=CAPACITY_503_BODY
            )

        with pytest.raises(AntigravityApiError):
            mw_ag.wrap_model_call(_make_request(ag), sync_ag_503)
        assert ag_sync_calls == 1
        assert sync_sleeps == []

        ag_single_calls = 0

        async def async_ag_503(req: ModelRequest) -> ModelResponse:
            nonlocal ag_single_calls
            ag_single_calls += 1
            raise AntigravityApiError(
                CAPACITY_503_MSG, status=503, body=CAPACITY_503_BODY
            )

        ans, rec = await mw_ag._acall_single_candidate(
            request=_make_request(ag),
            handler=async_ag_503,
            name="gemini-4-neon-high-oauth",
            client=ag,
            index=1,
        )
        assert ans is None
        assert rec is not None and rec.status_code == 503
        assert ag_single_calls == 1
        assert async_sleeps == []

    @pytest.mark.asyncio
    async def test_in_stream_400_after_text_does_not_set_mid_stream_and_retries_without_reasoning(
        self, events, monkeypatch
    ):
        client = ChatAntigravity(model="gemini-4-neon-high", api_key="test-token")
        seen_400s: list[AntigravityApiError] = []
        seen_reasoning_flags: list[bool] = []
        stream_calls = 0

        async def _fake_astream_raw(_payload):
            nonlocal stream_calls
            stream_calls += 1
            if stream_calls == 1:
                yield {
                    "response": {
                        "candidates": [
                            {"content": {"parts": [{"text": "partial answer before 400"}]}}
                        ]
                    }
                }
                yield {
                    "error": {
                        "code": 400,
                        "status": "INVALID_ARGUMENT",
                        "message": "Invalid thought signature in history",
                    }
                }
                return
            yield {
                "response": {
                    "candidates": [
                        {
                            "content": {"parts": [{"text": "recovered without reasoning"}]},
                            "finishReason": "STOP",
                        }
                    ]
                }
            }

        monkeypatch.setattr(client, "_astream_raw", _fake_astream_raw)

        mw = ModelResilienceMiddleware(
            primary_name="gemini-4-neon-high-oauth",
            primary_client=client,
            max_retries=3,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
        )

        async def async_handler(req: ModelRequest) -> ModelResponse:
            has_reasoning = any(
                bool((getattr(m, "additional_kwargs", None) or {}).get("reasoning_content"))
                for m in req.messages
            )
            seen_reasoning_flags.append(has_reasoning)
            parts: list[str] = []
            try:
                async for gen in req.model._astream(req.messages):
                    if gen.message.content:
                        parts.append(str(gen.message.content))
            except AntigravityApiError as exc:
                seen_400s.append(exc)
                raise
            return ModelResponse(result=[AIMessage("".join(parts))])

        messages_with_reasoning = [
            HumanMessage("first question"),
            AIMessage(
                content="prior answer",
                additional_kwargs={"reasoning_content": "prior chain of thought"},
            ),
            HumanMessage("follow up"),
        ]
        req = ModelRequest(
            model=client,
            messages=messages_with_reasoning,
            state={"messages": []},
        )
        result = await mw.awrap_model_call(req, async_handler)
        assert result.result[0].content == "recovered without reasoning"
        assert stream_calls == 2
        assert seen_reasoning_flags == [True, False]
        assert len(seen_400s) == 1
        assert seen_400s[0].status == 400
        assert seen_400s[0].mid_stream is False
        assert is_mid_stream_error(seen_400s[0]) is False

        # Sync _stream path has the exact same behavior: 400 stays mid_stream=False
        # and strips reasoning to retry, while capacity 503 after output still marks mid_stream.
        sync_calls = 0
        sync_400s: list[AntigravityApiError] = []
        sync_reasoning_flags: list[bool] = []

        def _fake_stream_raw(_payload):
            nonlocal sync_calls
            sync_calls += 1
            if sync_calls == 1:
                yield {
                    "response": {
                        "candidates": [
                            {"content": {"parts": [{"text": "sync partial"}]}}
                        ]
                    }
                }
                yield {
                    "error": {
                        "code": 400,
                        "status": "INVALID_ARGUMENT",
                        "message": "Invalid thought signature in history",
                    }
                }
                return
            yield {
                "response": {
                    "candidates": [
                        {
                            "content": {"parts": [{"text": "sync recovered"}]},
                            "finishReason": "STOP",
                        }
                    ]
                }
            }

        monkeypatch.setattr(client, "_stream_raw", _fake_stream_raw)

        def sync_handler(r: ModelRequest) -> ModelResponse:
            has_reasoning = any(
                bool((getattr(m, "additional_kwargs", None) or {}).get("reasoning_content"))
                for m in r.messages
            )
            sync_reasoning_flags.append(has_reasoning)
            parts: list[str] = []
            try:
                for gen in r.model._stream(r.messages):
                    if gen.message.content:
                        parts.append(str(gen.message.content))
            except AntigravityApiError as exc:
                sync_400s.append(exc)
                raise
            return ModelResponse(result=[AIMessage("".join(parts))])

        sync_result = mw.wrap_model_call(req, sync_handler)
        assert sync_result.result[0].content == "sync recovered"
        assert sync_calls == 2
        assert sync_reasoning_flags == [True, False]
        assert len(sync_400s) == 1
        assert sync_400s[0].mid_stream is False

        # Emitted-output tracking is still recorded separately from mid_stream:
        # if the stripped retry hits a pre-chunk capacity 503, it must NOT retry.
        sleep_spy = create_autospec(asyncio.sleep)
        monkeypatch.setattr(asyncio, "sleep", sleep_spy)
        follow_calls = 0

        async def _fake_astream_400_then_503(_payload):
            nonlocal follow_calls
            follow_calls += 1
            if follow_calls == 1:
                yield {
                    "response": {
                        "candidates": [
                            {"content": {"parts": [{"text": "already emitted"}]}}
                        ]
                    }
                }
                yield {
                    "error": {
                        "code": 400,
                        "status": "INVALID_ARGUMENT",
                        "message": "Bad reasoning payload",
                    }
                }
                return
            yield {
                "error": {
                    "code": 503,
                    "status": "UNAVAILABLE",
                    "message": "No capacity available for model gemini-4-neon-high on the server",
                }
            }

        monkeypatch.setattr(client, "_astream_raw", _fake_astream_400_then_503)
        with pytest.raises(AntigravityApiError, match="No capacity available") as exc_info:
            await mw.awrap_model_call(req, async_handler)
        assert exc_info.value.status == 503
        assert follow_calls == 2
        sleep_spy.assert_not_called()

    @pytest.mark.asyncio
    async def test_openrouter_normal_call_timeout_preserves_original_retry_and_fallback_behavior(
        self, events, monkeypatch
    ):
        from langgraph.errors import NodeTimeoutError

        async_sleeps: list[float] = []
        sync_sleeps: list[float] = []

        async def _fake_async_sleep(delay: float, *args, **kwargs):
            async_sleeps.append(delay)

        def _fake_sync_sleep(delay: float):
            sync_sleeps.append(delay)

        monkeypatch.setattr(
            asyncio, "sleep", create_autospec(asyncio.sleep, side_effect=_fake_async_sleep)
        )
        monkeypatch.setattr(
            time, "sleep", create_autospec(time.sleep, side_effect=_fake_sync_sleep)
        )

        primary = create_autospec(BaseChatModel, instance=True)
        primary.model = "openrouter/test-model"
        primary.metadata = {"manifest_model": "openrouter/test-model"}
        primary.profile = None

        fallback = create_autospec(BaseChatModel, instance=True)
        fallback.model = "openrouter/fallback-model"
        fallback.metadata = {"manifest_model": "openrouter/fallback-model"}
        fallback.profile = None

        mw = ModelResilienceMiddleware(
            primary_name="openrouter/test-model",
            primary_client=primary,
            fallbacks=[("openrouter/fallback-model", fallback)],
            max_retries=2,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
        )
        ok_resp = ModelResponse(result=[AIMessage("openrouter recovered")])

        # 1) Async: transient NodeTimeoutError on OpenRouter retries normally and succeeds.
        calls = 0

        async def transient_timeout_handler(req: ModelRequest) -> ModelResponse:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise NodeTimeoutError("model", 60.0, kind="run", run_timeout=60.0)
            return ok_resp

        result = await mw.awrap_model_call(_make_request(primary), transient_timeout_handler)
        assert result is ok_resp
        assert calls == 2
        assert async_sleeps == [1.0]

        # 2) Async: persistent NodeTimeoutError on OpenRouter exhausts primary retries and falls back.
        async_sleeps.clear()
        called_models: list[object] = []

        async def fallback_timeout_handler(req: ModelRequest) -> ModelResponse:
            called_models.append(req.model)
            if req.model is primary:
                raise NodeTimeoutError("model", 60.0, kind="run", run_timeout=60.0)
            return ok_resp

        result2 = await mw.awrap_model_call(_make_request(primary), fallback_timeout_handler)
        assert result2 is ok_resp
        assert called_models == [primary, primary, primary, fallback]
        assert async_sleeps == [1.0, 2.0]

        # 3) Sync: OpenRouter NodeTimeoutError also retries normally instead of early-returning.
        sync_calls = 0

        def sync_timeout_handler(req: ModelRequest) -> ModelResponse:
            nonlocal sync_calls
            sync_calls += 1
            if sync_calls == 1:
                raise NodeTimeoutError("model", 60.0, kind="run", run_timeout=60.0)
            return ok_resp

        assert mw.wrap_model_call(_make_request(primary), sync_timeout_handler) is ok_resp
        assert sync_calls == 2
        assert sync_sleeps == [1.0]

    @pytest.mark.asyncio
    async def test_fallback_antigravity_continuation_503_reports_503_not_primary_429(
        self, events, monkeypatch
    ):
        from datetime import datetime, timedelta, timezone

        from ptc_agent.agent.middleware.model_resilience import _RemoteQuotaExhaustedError
        from src.dalton.llm.unattended_fallback import ChannelTurnQuotaFallbackController
        from src.llms.provider_errors import ProviderRefusal

        sleep_spy = create_autospec(asyncio.sleep)
        monkeypatch.setattr(asyncio, "sleep", sleep_spy)

        primary = create_autospec(BaseChatModel, instance=True)
        primary.model = "claude-opus-5-5-oauth"
        primary.metadata = {
            "manifest_model": "claude-opus-5-5-oauth",
            "billing_type": "oauth",
        }
        primary.profile = None

        ag_fallback = _make_antigravity_double("gemini-4-neon-high-oauth")

        controller = create_autospec(ChannelTurnQuotaFallbackController, instance=True)
        controller.active_candidate = None
        resolve_calls = 0

        async def _fake_resolve(
            *,
            primary_name: str,
            primary_client,
            exc: BaseException,
            tried_models: set[str],
        ):
            nonlocal resolve_calls
            resolve_calls += 1
            if resolve_calls == 1:
                return (
                    "gemini-4-neon-high-oauth",
                    ag_fallback,
                    {"fallback_model": "gemini-4-neon-high-oauth"},
                )
            return None

        controller.resolve_mid_turn_fallback.side_effect = _fake_resolve

        resilience = ModelResilienceMiddleware(
            primary_name="claude-opus-5-5-oauth",
            primary_client=primary,
            fallbacks=[],
            max_retries=3,
            backoff_factor=2.0,
            initial_delay=1.0,
            max_delay=60.0,
            jitter=False,
            channel_quota_fallback=controller,
        )
        empty_retry = EmptyToolCallRetryMiddleware(max_retries=2)

        reset_dt = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(hours=2)
        primary_429 = _RemoteQuotaExhaustedError(
            "claude-opus-5-5-oauth quota exhausted",
            429,
            expires_at=reset_dt.timestamp(),
            provider_refusal=ProviderRefusal("plan_limit", until=reset_dt),
        )
        continuation_503 = AntigravityApiError(
            CAPACITY_503_MSG, status=503, body=CAPACITY_503_BODY, mid_stream=False
        )
        call_sequence: list[str] = []

        async def inner_handler(req: ModelRequest) -> ModelResponse:
            model_name = req.model.model
            call_sequence.append(model_name)
            if model_name == "claude-opus-5-5-oauth":
                raise primary_429
            if len(call_sequence) == 2:
                return ModelResponse(
                    result=[
                        AIMessage(
                            "partial fallback output before cap",
                            response_metadata={"finish_reason": "MAX_TOKENS"},
                        )
                    ]
                )
            raise continuation_503

        async def outer_handler(req: ModelRequest) -> ModelResponse:
            return await empty_retry.awrap_model_call(req, inner_handler)

        with pytest.raises(AntigravityApiError) as exc_info:
            await resilience.awrap_model_call(_make_request(primary), outer_handler)

        assert exc_info.value is continuation_503
        assert exc_info.value.status == 503
        assert call_sequence == [
            "claude-opus-5-5-oauth",
            "gemini-4-neon-high-oauth",
            "gemini-4-neon-high-oauth",
        ]
        sleep_spy.assert_not_called()
        trace = getattr(exc_info.value, RESILIENCE_TRACE_ATTR)
        assert [m["model"] for m in trace["attempted_models"]] == [
            "claude-opus-5-5-oauth",
            "gemini-4-neon-high-oauth",
        ]
        assert [m["status_code"] for m in trace["attempted_models"]] == [429, 503]


