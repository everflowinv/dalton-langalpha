"""Focused unit tests for Antigravity CLI-compatible wire headers, systemInstruction, and tool schemas."""

from __future__ import annotations

import asyncio
import gzip
import json
from typing import Any

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from src.dalton.llm.providers.antigravity import client as ag_client
from src.dalton.llm.providers.antigravity.client import (
    ANTIGRAVITY_USER_AGENT,
    ChatAntigravity,
    _openai_tool_to_declaration,
    _sanitize_gemini_schema,
    _uppercase_gemini_schema_types,
)

_EXPECTED_CLI_UA = (
    "antigravity/cli/1.5.24 (aidev_client; os_type=darwin; arch=arm64; "
    "cl=1035940972; auth_method=consumer)"
)


def _sse_response_bytes(text: str) -> bytes:
    frame = {
        "response": {
            "candidates": [
                {
                    "content": {"parts": [{"text": text}]},
                    "finishReason": "STOP",
                }
            ]
        }
    }
    return f"data: {json.dumps(frame)}\n\n".encode()


def test_sync_stream_actual_httpx_request_headers_and_gzip_sse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[httpx.Request] = []
    real_client_cls = httpx.Client

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            content=gzip.compress(_sse_response_bytes("sync ok")),
            headers={
                "Content-Encoding": "gzip",
                "Content-Type": "text/event-stream",
            },
        )

    transport = httpx.MockTransport(_handler)

    def _patched_client(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = transport
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr(ag_client.httpx, "Client", _patched_client)

    model = ChatAntigravity(model="gemini-4-neon-high", api_key="tok-sync")
    chunks = list(model._stream([SystemMessage(content="Be concise."), HumanMessage(content="hi")]))
    final = model._final_message([c.message for c in chunks])

    assert final.content == "sync ok"
    assert len(captured) == 1
    req = captured[0]

    assert req.headers["user-agent"] == _EXPECTED_CLI_UA
    assert ANTIGRAVITY_USER_AGENT == _EXPECTED_CLI_UA
    assert req.headers["accept-encoding"] == "gzip"
    assert req.headers["authorization"] == "Bearer tok-sync"
    assert req.headers["content-type"] == "application/json"
    assert "accept" not in req.headers
    assert "connection" not in req.headers

    body = json.loads(req.content)
    assert body["request"]["systemInstruction"] == {
        "role": "user",
        "parts": [{"text": "Be concise."}],
    }


@pytest.mark.asyncio
async def test_async_stream_actual_httpx_request_headers_and_gzip_sse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[httpx.Request] = []
    real_async_client_cls = httpx.AsyncClient

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            content=gzip.compress(_sse_response_bytes("async ok")),
            headers={
                "Content-Encoding": "gzip",
                "Content-Type": "text/event-stream",
            },
        )

    transport = httpx.MockTransport(_handler)

    def _patched_async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return real_async_client_cls(*args, **kwargs)

    monkeypatch.setattr(ag_client.httpx, "AsyncClient", _patched_async_client)

    model = ChatAntigravity(model="claude-opus-5-5-high", api_key="tok-async")
    chunks = [
        c.message
        async for c in model._astream([SystemMessage(content="System text"), HumanMessage(content="hi")])
    ]
    final = model._final_message(chunks)

    assert final.content == "async ok"
    assert len(captured) == 1
    req = captured[0]

    assert req.headers["user-agent"] == _EXPECTED_CLI_UA
    assert req.headers["accept-encoding"] == "gzip"
    assert req.headers["authorization"] == "Bearer tok-async"
    assert req.headers["content-type"] == "application/json"
    assert "accept" not in req.headers
    assert "connection" not in req.headers

    body = json.loads(req.content)
    request_uuid = body["requestId"].split("/")[3]
    assert body["request"]["labels"]["model_enum"] == "MODEL_PLACEHOLDER_M402"
    assert body["request"]["labels"]["trajectory_id"] == request_uuid
    assert body["request"]["labels"]["trajectory_source"] == "CORTEX_TRAJECTORY_SOURCE_CLI"
    assert body["request"]["labels"]["used_claude"] == "true"


@pytest.mark.asyncio
async def test_custom_default_headers_and_auth_precedence_on_actual_httpx_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sync_captured: list[httpx.Request] = []
    async_captured: list[httpx.Request] = []
    real_client_cls = httpx.Client
    real_async_client_cls = httpx.AsyncClient

    def _sync_handler(request: httpx.Request) -> httpx.Response:
        sync_captured.append(request)
        return httpx.Response(200, content=_sse_response_bytes("ok"))

    def _async_handler(request: httpx.Request) -> httpx.Response:
        async_captured.append(request)
        return httpx.Response(200, content=_sse_response_bytes("ok"))

    monkeypatch.setattr(
        ag_client.httpx,
        "Client",
        lambda *args, **kwargs: real_client_cls(*args, transport=httpx.MockTransport(_sync_handler), **kwargs),
    )
    monkeypatch.setattr(
        ag_client.httpx,
        "AsyncClient",
        lambda *args, **kwargs: real_async_client_cls(
            *args, transport=httpx.MockTransport(_async_handler), **kwargs
        ),
    )

    model = ChatAntigravity(
        model="gemini-4-carbon-high",
        api_key="real-oauth-token",
        user_agent="custom-agent/1.0",
        default_headers={
            "X-Dalton-Trace": "trace-42",
            "accept-encoding": "identity",
            # Lowercase collisions must not duplicate or override managed headers.
            "authorization": "Bearer stale-token",
            "content-type": "text/plain",
            "user-agent": "wrong-agent",
        },
    )

    list(model._stream([HumanMessage(content="sync")]))
    _ = [c async for c in model._astream([HumanMessage(content="async")])]

    for req in (sync_captured[0], async_captured[0]):
        assert req.headers.get_list("authorization") == ["Bearer real-oauth-token"]
        assert req.headers.get_list("content-type") == ["application/json"]
        assert req.headers.get_list("user-agent") == ["custom-agent/1.0"]
        assert req.headers.get_list("accept-encoding") == ["identity"]
        assert req.headers["x-dalton-trace"] == "trace-42"
        assert "accept" not in req.headers
        assert "connection" not in req.headers


def test_system_instruction_sets_role_user_and_preserves_exact_text() -> None:
    model = ChatAntigravity(model="gemini-4-hydrogen-high", api_key="test")

    payload = model._build_payload(
        [
            SystemMessage(content="Primary system rule."),
            SystemMessage(content="Secondary instruction."),
            HumanMessage(content="Question"),
        ]
    )
    assert payload["request"]["systemInstruction"] == {
        "role": "user",
        "parts": [
            {"text": "Primary system rule."},
            {"text": "Secondary instruction."},
        ],
    }

    no_sys_payload = model._build_payload([HumanMessage(content="Question")])
    assert "systemInstruction" not in no_sys_payload["request"]


def test_schema_uppercase_types_preserves_nullable_nested_structure_and_non_type_strings() -> None:
    tool_spec = {
        "type": "function",
        "function": {
            "name": "complex_query",
            "description": "Accepts string, object, integer, and type filters.",
            "parameters": {
                "$defs": {
                    "Metric": {
                        "type": "object",
                        "properties": {
                            "value": {"type": "number"},
                            "count": {"anyOf": [{"type": "null"}, {"type": "integer"}]},
                            "active": {"type": "boolean"},
                        },
                        "required": ["value"],
                    }
                },
                "type": "object",
                "properties": {
                    # Property literally named "type" whose enum values look like JSON types.
                    "type": {
                        "type": "string",
                        "enum": ["string", "object", "array", "integer", "type"],
                        "description": "Must stay lowercase string enum",
                        "title": "object",
                        "format": "custom-string",
                    },
                    # Property literally named "properties" with nested "items" property.
                    "properties": {
                        "type": "object",
                        "properties": {
                            "items": {
                                "type": "array",
                                "items": {
                                    "allOf": [{"$ref": "#/$defs/Metric"}],
                                    "description": "Metric entry",
                                },
                            },
                            "nullable": {"type": ["string", "null"]},
                            "anyOf": {"type": "null"},
                        },
                        "required": ["items", "nullable"],
                    },
                    "matrix": {
                        "type": "array",
                        "items": {
                            "type": "array",
                            "items": {"type": "number"},
                        },
                    },
                },
                "required": ["type", "properties"],
            },
        },
    }

    decl = _openai_tool_to_declaration(tool_spec)
    assert decl is not None
    assert decl["name"] == "complex_query"
    assert decl["description"] == "Accepts string, object, integer, and type filters."

    params = decl["parameters"]
    assert params["type"] == "OBJECT"
    assert params["required"] == ["type", "properties"]

    # Property named "type": key, enum, description, title, format stay untouched; only schema type keyword uppercases.
    assert "type" in params["properties"]
    assert params["properties"]["type"] == {
        "type": "STRING",
        "enum": ["string", "object", "array", "integer", "type"],
        "description": "Must stay lowercase string enum",
        "title": "object",
        "format": "custom-string",
    }

    nested_props = params["properties"]["properties"]
    assert nested_props["type"] == "OBJECT"
    assert nested_props["required"] == ["items", "nullable"]
    assert nested_props["properties"]["nullable"] == {"type": "STRING", "nullable": True}
    assert nested_props["properties"]["anyOf"] == {"type": "STRING", "nullable": True}

    metric_item = nested_props["properties"]["items"]["items"]
    assert nested_props["properties"]["items"]["type"] == "ARRAY"
    assert metric_item["type"] == "OBJECT"
    assert metric_item["description"] == "Metric entry"
    assert metric_item["properties"]["value"] == {"type": "NUMBER"}
    assert metric_item["properties"]["count"] == {"type": "INTEGER", "nullable": True}
    assert metric_item["properties"]["active"] == {"type": "BOOLEAN"}
    assert metric_item["required"] == ["value"]

    assert params["properties"]["matrix"] == {
        "type": "ARRAY",
        "items": {"type": "ARRAY", "items": {"type": "NUMBER"}},
    }

    # Unknown type values and arbitrary non-schema dicts must remain untouched.
    edge = _uppercase_gemini_schema_types(
        {
            "type": "custom_scalar",
            "default": {"type": "string"},
            "examples": [{"type": "object"}],
            "additionalProperties": {"type": "boolean"},
        }
    )
    assert edge == {
        "type": "custom_scalar",
        "default": {"type": "string"},
        "examples": [{"type": "object"}],
        "additionalProperties": {"type": "BOOLEAN"},
    }

    # Backward compatibility: _sanitize_gemini_schema itself keeps lowercase types.
    sanitized_direct = _sanitize_gemini_schema({"type": "object", "properties": {"a": {"type": "string"}}})
    assert sanitized_direct == {"type": "object", "properties": {"a": {"type": "string"}}}


@pytest.mark.parametrize(
    ("model_id", "max_tokens", "thinking_level", "expected_enum", "expected_claude"),
    [
        ("gemini-4-neon-high", 262144, "HIGH", "MODEL_PLACEHOLDER_M532", "false"),
        ("gemini-4-hydrogen-xhigh", 262144, "XHIGH", "MODEL_PLACEHOLDER_M528", "false"),
        ("gemini-4-carbon-medium", 262144, "MEDIUM", "MODEL_PLACEHOLDER_M437", "false"),
        ("claude-opus-5-5-high", 128000, "HIGH", "MODEL_PLACEHOLDER_M402", "true"),
        ("claude-sonnet-5-5-low", 128000, "LOW", "MODEL_PLACEHOLDER_M403", "true"),
    ],
)
def test_target_models_preserve_tools_messages_and_generation_config(
    model_id: str,
    max_tokens: int,
    thinking_level: str,
    expected_enum: str,
    expected_claude: str,
) -> None:
    base = ChatAntigravity(
        model=model_id,
        api_key="test",
        max_output_tokens=max_tokens,
        include_thoughts=True,
    )
    bound = base.bind_tools(
        [
            {
                "type": "function",
                "function": {
                    "name": "get_quote",
                    "description": "Fetch quote",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "symbol": {"type": "string"},
                            "limit": {"type": ["integer", "null"]},
                        },
                        "required": ["symbol"],
                    },
                },
            }
        ]
    )

    messages = [
        SystemMessage(content="You are an analyst."),
        HumanMessage(content="Get AAPL quote"),
        AIMessage(
            content="",
            tool_calls=[{"id": "call_1", "name": "get_quote", "args": {"symbol": "AAPL"}}],
        ),
        ToolMessage(content='{"price": 210.5}', tool_call_id="call_1", name="get_quote"),
    ]
    payload = bound._build_payload(messages)

    assert payload["model"] == model_id
    assert payload["userAgent"] == "antigravity"
    assert payload["requestType"] == "agent"

    req = payload["request"]
    request_uuid = payload["requestId"].split("/")[3]
    assert req["systemInstruction"] == {"role": "user", "parts": [{"text": "You are an analyst."}]}
    assert req["generationConfig"] == {
        "maxOutputTokens": max_tokens,
        "thinkingConfig": {"includeThoughts": True, "thinkingLevel": thinking_level},
    }
    assert req["labels"]["model_enum"] == expected_enum
    assert req["labels"]["trajectory_id"] == request_uuid
    assert req["labels"]["trajectory_source"] == "CORTEX_TRAJECTORY_SOURCE_CLI"
    assert req["labels"]["used_claude"] == expected_claude
    assert req["labels"]["used_claude_conservative"] == expected_claude
    assert req["labels"]["used_non_gemini_model"] == expected_claude

    decl = req["tools"][0]["functionDeclarations"][0]
    assert decl["name"] == "get_quote"
    assert decl["parameters"] == {
        "type": "OBJECT",
        "properties": {
            "symbol": {"type": "STRING"},
            "limit": {"type": "INTEGER", "nullable": True},
        },
        "required": ["symbol"],
    }

    assert len(req["contents"]) == 3
    assert req["contents"][0] == {"role": "user", "parts": [{"text": "Get AAPL quote"}]}
    assert req["contents"][1]["role"] == "model"
    assert req["contents"][1]["parts"][0]["functionCall"] == {
        "name": "get_quote",
        "args": {"symbol": "AAPL"},
        "id": "call_1",
    }
    assert req["contents"][2] == {
        "role": "user",
        "parts": [
            {
                "functionResponse": {
                    "name": "get_quote",
                    "response": {"price": 210.5},
                    "id": "call_1",
                }
            }
        ],
    }


@pytest.mark.asyncio
async def test_concurrent_async_streams_on_shared_client_isolate_request_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_bodies: list[dict[str, Any]] = []
    real_async_client_cls = httpx.AsyncClient

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured_bodies.append(body)
        prompt = body["request"]["contents"][0]["parts"][0]["text"]
        return httpx.Response(200, content=_sse_response_bytes(f"reply:{prompt}"))

    monkeypatch.setattr(
        ag_client.httpx,
        "AsyncClient",
        lambda *args, **kwargs: real_async_client_cls(
            *args, transport=httpx.MockTransport(_handler), **kwargs
        ),
    )

    shared_client = ChatAntigravity(model="gemini-4-neon-high", api_key="tok-shared")

    async def _run_turn(label: str) -> str:
        chunks = [c.message async for c in shared_client._astream([HumanMessage(content=label)])]
        return str(shared_client._final_message(chunks).content)

    res_a, res_b = await asyncio.gather(_run_turn("alpha"), _run_turn("beta"))
    assert {res_a, res_b} == {"reply:alpha", "reply:beta"}
    assert len(captured_bodies) == 2
    assert captured_bodies[0]["requestId"] != captured_bodies[1]["requestId"]
    assert (
        captured_bodies[0]["request"]["labels"]["request_id"]
        != captured_bodies[1]["request"]["labels"]["request_id"]
    )
    assert (
        captured_bodies[0]["request"]["labels"]["trajectory_id"]
        != captured_bodies[1]["request"]["labels"]["trajectory_id"]
    )
    assert captured_bodies[0]["request"]["sessionId"] != captured_bodies[1]["request"]["sessionId"]
