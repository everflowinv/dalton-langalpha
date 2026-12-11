from __future__ import annotations

import json

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage

from src.dalton.llm.providers.antigravity.client import (
    ANTIGRAVITY_DEFAULT_CASCADE_ID,
    ANTIGRAVITY_DEFAULT_LAST_STEP_INDEX,
    ANTIGRAVITY_TRAJECTORY_SOURCE,
    ChatAntigravity,
)

_FIXED_REQUEST_LABELS = {
    "cascade_id": "00000000-0000-4000-8000-000000000000",
    "root_cascade_id": "00000000-0000-4000-8000-000000000000",
    "last_step_index": "0",
}


def test_request_labels_identify_the_generated_request() -> None:
    assert ANTIGRAVITY_DEFAULT_CASCADE_ID == _FIXED_REQUEST_LABELS["cascade_id"]
    assert ANTIGRAVITY_DEFAULT_LAST_STEP_INDEX == _FIXED_REQUEST_LABELS["last_step_index"]

    client = ChatAntigravity(model="gemini-4-neon-high", api_key="test")
    first = client._build_payload([HumanMessage(content="hello")])
    second = client._build_payload([HumanMessage(content="hello")])

    for payload in (first, second):
        request_uuid = payload["requestId"].split("/")[3]
        request = httpx.Request("POST", client._endpoint(), json=payload)
        body = json.loads(request.content)
        labels = body["request"]["labels"]
        assert labels == {
            **_FIXED_REQUEST_LABELS,
            "request_id": f"{request_uuid}-0",
            "trajectory_id": request_uuid,
            "trajectory_source": ANTIGRAVITY_TRAJECTORY_SOURCE,
            "model_enum": "MODEL_PLACEHOLDER_M532",
            "used_claude": "false",
            "used_claude_conservative": "false",
            "used_non_gemini_model": "false",
        }
        assert body["model"] == "gemini-4-neon-high"
        assert body["request"]["contents"][0]["parts"][0]["text"] == "hello"

    assert first["request"]["labels"]["request_id"] != second["request"]["labels"]["request_id"]
    assert first["request"]["labels"]["trajectory_id"] != second["request"]["labels"]["trajectory_id"]
    for fixed_key, fixed_value in _FIXED_REQUEST_LABELS.items():
        assert first["request"]["labels"][fixed_key] == fixed_value
        assert second["request"]["labels"][fixed_key] == fixed_value


@pytest.mark.parametrize(
    ("model", "expected_enum", "expected_used_claude", "expected_non_gemini"),
    [
        ("claude-opus-5-5-low", "MODEL_PLACEHOLDER_M400", "true", "true"),
        ("claude-opus-5-5-medium", "MODEL_PLACEHOLDER_M401", "true", "true"),
        ("claude-opus-5-5-high", "MODEL_PLACEHOLDER_M402", "true", "true"),
        ("claude-sonnet-5-5-low", "MODEL_PLACEHOLDER_M403", "true", "true"),
        ("claude-sonnet-5-5-medium", "MODEL_PLACEHOLDER_M404", "true", "true"),
        ("claude-sonnet-5-5-high", "MODEL_PLACEHOLDER_M405", "true", "true"),
        ("gemini-4-carbon-low", "MODEL_PLACEHOLDER_M438", "false", "false"),
        ("gemini-4-carbon-medium", "MODEL_PLACEHOLDER_M437", "false", "false"),
        ("gemini-4-carbon-high", "MODEL_PLACEHOLDER_M427", "false", "false"),
        ("gemini-4-hydrogen-low", "MODEL_PLACEHOLDER_M527", "false", "false"),
        ("gemini-4-hydrogen-medium", "MODEL_PLACEHOLDER_M526", "false", "false"),
        ("gemini-4-hydrogen-high", "MODEL_PLACEHOLDER_M525", "false", "false"),
        ("gemini-4-hydrogen-xhigh", "MODEL_PLACEHOLDER_M528", "false", "false"),
        ("gemini-4-neon-low", "MODEL_PLACEHOLDER_M534", "false", "false"),
        ("gemini-4-neon-medium", "MODEL_PLACEHOLDER_M533", "false", "false"),
        ("gemini-4-neon-high", "MODEL_PLACEHOLDER_M532", "false", "false"),
        ("gemini-4-neon-xhigh", "MODEL_PLACEHOLDER_M535", "false", "false"),
    ],
)
def test_observed_models_emit_full_model_enum_and_current_model_labels(
    model: str,
    expected_enum: str,
    expected_used_claude: str,
    expected_non_gemini: str,
) -> None:
    client = ChatAntigravity(model=model, api_key="test")
    payload = client._build_payload([HumanMessage(content="ping")])
    request_uuid = payload["requestId"].split("/")[3]
    labels = payload["request"]["labels"]

    assert labels == {
        **_FIXED_REQUEST_LABELS,
        "request_id": f"{request_uuid}-0",
        "trajectory_id": request_uuid,
        "trajectory_source": "CORTEX_TRAJECTORY_SOURCE_CLI",
        "model_enum": expected_enum,
        "used_claude": expected_used_claude,
        "used_claude_conservative": expected_used_claude,
        "used_non_gemini_model": expected_non_gemini,
    }


@pytest.mark.parametrize(
    ("model", "expected_extra"),
    [
        (
            "gemini-2.5-pro",
            {
                "used_claude": "false",
                "used_claude_conservative": "false",
                "used_non_gemini_model": "false",
            },
        ),
        (
            "gemini-4-carbon-xhigh",
            {
                "used_claude": "false",
                "used_claude_conservative": "false",
                "used_non_gemini_model": "false",
            },
        ),
        (
            "claude-opus-5-5-xhigh",
            {
                "used_claude": "true",
                "used_claude_conservative": "true",
                "used_non_gemini_model": "true",
            },
        ),
        (
            "gpt-oss-120b",
            {
                "used_claude": "false",
                "used_claude_conservative": "false",
                "used_non_gemini_model": "true",
            },
        ),
        ("opaque-custom-model", {}),
        ("", {}),
    ],
)
def test_unobserved_and_unknown_models_omit_model_enum_and_uncertain_used_labels(
    model: str,
    expected_extra: dict[str, str],
) -> None:
    client = ChatAntigravity(model=model, api_key="test")
    payload = client._build_payload([HumanMessage(content="ping")])
    request_uuid = payload["requestId"].split("/")[3]
    labels = payload["request"]["labels"]

    assert "model_enum" not in labels
    assert labels == {
        **_FIXED_REQUEST_LABELS,
        "request_id": f"{request_uuid}-0",
        "trajectory_id": request_uuid,
        "trajectory_source": "CORTEX_TRAJECTORY_SOURCE_CLI",
        **expected_extra,
    }


def test_used_labels_depend_only_on_current_model_not_conversation_history() -> None:
    claude_history = [
        HumanMessage(content="first"),
        AIMessage(
            content="reply from claude",
            response_metadata={"model_name": "claude-opus-5-5-high"},
        ),
        HumanMessage(content="now on gemini"),
    ]
    gemini_client = ChatAntigravity(model="gemini-4-neon-medium", api_key="test")
    gemini_labels = gemini_client._build_payload(claude_history)["request"]["labels"]
    assert gemini_labels["model_enum"] == "MODEL_PLACEHOLDER_M533"
    assert gemini_labels["used_claude"] == "false"
    assert gemini_labels["used_claude_conservative"] == "false"
    assert gemini_labels["used_non_gemini_model"] == "false"
    for fixed_key, fixed_value in _FIXED_REQUEST_LABELS.items():
        assert gemini_labels[fixed_key] == fixed_value

    gemini_history = [
        HumanMessage(content="first"),
        AIMessage(
            content="reply from gemini",
            response_metadata={"model_name": "gemini-4-neon-high"},
        ),
        HumanMessage(content="now on claude"),
    ]
    claude_client = ChatAntigravity(model="claude-sonnet-5-5-low", api_key="test")
    claude_labels = claude_client._build_payload(gemini_history)["request"]["labels"]
    assert claude_labels["model_enum"] == "MODEL_PLACEHOLDER_M403"
    assert claude_labels["used_claude"] == "true"
    assert claude_labels["used_claude_conservative"] == "true"
    assert claude_labels["used_non_gemini_model"] == "true"
    for fixed_key, fixed_value in _FIXED_REQUEST_LABELS.items():
        assert claude_labels[fixed_key] == fixed_value


def test_per_call_metadata_isolation_on_shared_client_instance() -> None:
    raw_tools = [
        {
            "name": "lookup",
            "description": "Lookup value",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
            },
        }
    ]
    client = ChatAntigravity(
        model="gemini-4-neon-high",
        api_key="test",
        default_headers={"X-Client-Tag": "dalton"},
        tools=raw_tools,
    )

    payload_a = client._build_payload([HumanMessage(content="turn A")])
    payload_b = client._build_payload([HumanMessage(content="turn B")])

    assert payload_a["requestId"] != payload_b["requestId"]
    assert payload_a["request"]["labels"]["request_id"] != payload_b["request"]["labels"]["request_id"]
    assert payload_a["request"]["labels"]["trajectory_id"] != payload_b["request"]["labels"]["trajectory_id"]
    assert payload_a["request"]["sessionId"] != payload_b["request"]["sessionId"]
    assert payload_a["request"]["contents"][0]["parts"][0]["text"] == "turn A"
    assert payload_b["request"]["contents"][0]["parts"][0]["text"] == "turn B"
    # Mutating one payload must not affect another call or the shared client instance.
    payload_a["request"]["labels"]["extra"] = "mutated"
    payload_a["request"]["labels"]["cascade_id"] = "mutated"
    assert "extra" not in payload_b["request"]["labels"]
    for fixed_key, fixed_value in _FIXED_REQUEST_LABELS.items():
        assert payload_b["request"]["labels"][fixed_key] == fixed_value
    assert client.default_headers == {"X-Client-Tag": "dalton"}
    assert client.tools[0]["parameters"]["type"] == "object"
