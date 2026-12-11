from __future__ import annotations

import copy
import json
from typing import Any

import httpx
import pytest
from langchain_core.messages import HumanMessage
from langchain_core.tools import tool

from src.dalton.llm.providers.antigravity import client as ag_client
from src.dalton.llm.providers.antigravity.client import (
    _ANTIGRAVITY_DEFAULT_TOOL_DECLARATIONS,
    _DEFAULT_TOOL_DECLARATIONS_PATH,
    ANTIGRAVITY_DEFAULT_CASCADE_ID,
    ANTIGRAVITY_DEFAULT_LAST_STEP_INDEX,
    ChatAntigravity,
)

_EXPECTED_DEFAULT_TOOL_NAMES = [
    "read_file",
    "run_command",
    "manage_task",
    "update_steps",
    "send_message",
    "schedule",
    "invoke_subagent",
    "define_subagent",
    "manage_subagents",
    "write_file",
    "edit_file",
    "search_web",
    "run_workflow",
    "swarm",
    "ask_question",
]

_EXPECTED_REQUIRED_BY_NAME: dict[str, list[str] | None] = {
    "read_file": ["Path"],
    "run_command": ["CommandLine", "toolSummary", "WaitMsBeforeAsync"],
    "manage_task": ["Action"],
    "update_steps": ["steps"],
    "send_message": ["Recipient", "Message"],
    "schedule": ["Prompt"],
    "invoke_subagent": ["TypeName", "Role", "Prompt"],
    "define_subagent": ["Name", "Description", "SystemPrompt"],
    "manage_subagents": ["Action"],
    "write_file": ["Path", "Content"],
    "edit_file": ["Path"],
    "search_web": ["query"],
    "run_workflow": None,
    "swarm": ["action"],
    "ask_question": ["questions"],
}

_EXPECTED_PROPERTY_NAMES_BY_TOOL: dict[str, set[str]] = {
    "read_file": {"ByteOffset", "EndLine", "Path", "StartLine"},
    "run_command": {
        "CommandLine",
        "IsDaemon",
        "NotificationTimeoutSeconds",
        "WaitMsBeforeAsync",
        "toolSummary",
    },
    "manage_task": {"Action", "Input", "TaskId"},
    "update_steps": {"steps"},
    "send_message": {"Message", "Recipient"},
    "schedule": {
        "CronExpression",
        "DurationSeconds",
        "ExactTiming",
        "IsDaemon",
        "MaxIterations",
        "Prompt",
        "TimerCondition",
    },
    "invoke_subagent": {"Model", "Prompt", "Role", "TypeName", "Workspace"},
    "define_subagent": {
        "Description",
        "EnableMCPTools",
        "EnableSubagentTools",
        "EnableWriteTools",
        "Name",
        "SystemPrompt",
    },
    "manage_subagents": {"Action", "ConversationIds"},
    "write_file": {"Append", "ArtifactMetadata", "Content", "Overwrite", "Path"},
    "edit_file": {"ArtifactMetadata", "Edits", "Path", "Replacement", "Target"},
    "search_web": {"domain", "query"},
    "run_workflow": {
        "Args",
        "Cwd",
        "Description",
        "Script",
        "ScriptPath",
        "WaitMsBeforeAsync",
    },
    "swarm": {
        "action",
        "all",
        "brief",
        "fork",
        "model",
        "n",
        "name",
        "tasks",
        "title",
        "workspace",
    },
    "ask_question": {"questions"},
}


def _collect_descriptions(node: Any) -> list[str]:
    descriptions: list[str] = []
    if isinstance(node, dict):
        if "description" in node:
            descriptions.append(node["description"])
        for value in node.values():
            descriptions.extend(_collect_descriptions(value))
    elif isinstance(node, list):
        for item in node:
            descriptions.extend(_collect_descriptions(item))
    return descriptions


def test_default_tool_declarations_schema_and_descriptions() -> None:
    bundled = json.loads(_DEFAULT_TOOL_DECLARATIONS_PATH.read_text(encoding="utf-8"))
    assert len(bundled) == 15
    assert list(_ANTIGRAVITY_DEFAULT_TOOL_DECLARATIONS) == bundled

    names = [decl["name"] for decl in _ANTIGRAVITY_DEFAULT_TOOL_DECLARATIONS]
    assert names == _EXPECTED_DEFAULT_TOOL_NAMES

    by_name = {decl["name"]: decl for decl in _ANTIGRAVITY_DEFAULT_TOOL_DECLARATIONS}
    for name in _EXPECTED_DEFAULT_TOOL_NAMES:
        decl = by_name[name]
        assert decl["description"] == "Temporarily unavailable."
        descriptions = _collect_descriptions(decl)
        assert descriptions
        assert all(desc == "Temporarily unavailable." for desc in descriptions)

        params = decl["parameters"]
        assert params["type"] == "OBJECT"
        assert set(params["properties"].keys()) == _EXPECTED_PROPERTY_NAMES_BY_TOOL[name]
        expected_required = _EXPECTED_REQUIRED_BY_NAME[name]
        if expected_required is None:
            assert "required" not in params
        else:
            assert params["required"] == expected_required

    assert by_name["manage_task"]["parameters"]["properties"]["Action"]["enum"] == [
        "list",
        "kill",
        "status",
        "send_input",
    ]
    assert by_name["update_steps"]["parameters"]["properties"]["steps"]["maxItems"] == "12"
    assert (
        by_name["update_steps"]["parameters"]["properties"]["steps"]["items"]["properties"][
            "status"
        ]["enum"]
        == ["pending", "in_progress", "done", "skipped", "failed"]
    )
    assert by_name["send_message"]["parameters"]["properties"]["Message"]["minLength"] == "1"
    assert by_name["invoke_subagent"]["parameters"]["properties"]["Model"]["enum"] == [
        "inherit",
        "flash_lite",
        "flash",
        "pro",
    ]
    assert by_name["manage_subagents"]["parameters"]["properties"]["Action"]["enum"] == [
        "list",
        "kill",
        "kill_all",
    ]
    assert by_name["write_file"]["parameters"]["properties"]["ArtifactMetadata"]["required"] == [
        "Summary",
        "UserFacing",
        "RequestFeedback",
    ]
    assert (
        by_name["edit_file"]["parameters"]["properties"]["Edits"]["items"]["properties"]["Target"][
            "minLength"
        ]
        == "1"
    )
    assert by_name["search_web"]["parameters"]["properties"]["query"] == {"type": "STRING"}
    assert by_name["swarm"]["parameters"]["properties"]["n"]["minimum"] == 1
    assert by_name["swarm"]["parameters"]["properties"]["workspace"]["enum"] == [
        "inherit",
        "share",
        "branch",
    ]
    questions_schema = by_name["ask_question"]["parameters"]["properties"]["questions"]
    assert questions_schema["minItems"] == "1"
    assert "description" not in questions_schema
    assert questions_schema["items"]["properties"]["options"]["minItems"] == "2"
    assert questions_schema["items"]["properties"]["question"]["minLength"] == "1"


@pytest.mark.parametrize("model", ["gemini-4-neon-high", "claude-opus-5-5-high"])
def test_absent_bound_tools_still_emits_all_15_default_declarations(model: str) -> None:
    client = ChatAntigravity(model=model, api_key="test")
    assert client.tools == []

    payload = client._build_payload([HumanMessage(content="hello")])
    declarations = payload["request"]["tools"][0]["functionDeclarations"]

    assert [decl["name"] for decl in declarations] == _EXPECTED_DEFAULT_TOOL_NAMES
    assert declarations == list(_ANTIGRAVITY_DEFAULT_TOOL_DECLARATIONS)
    assert payload["request"]["toolConfig"] == {
        "functionCallingConfig": {"mode": "NONE"},
    }
    assert client.tools == []


@pytest.mark.parametrize("model", ["gemini-4-neon-high", "claude-opus-5-5-high"])
def test_text_only_request_disables_function_calling_while_bound_tools_stay_unchanged(
    model: str,
) -> None:
    client = ChatAntigravity(model=model, api_key="test")
    empty_bound = client.bind_tools([])

    for text_only_client in (client, empty_bound):
        first = text_only_client._build_payload([HumanMessage(content="Summarize this page.")])
        req = first["request"]
        assert [decl["name"] for decl in req["tools"][0]["functionDeclarations"]] == (
            _EXPECTED_DEFAULT_TOOL_NAMES
        )
        assert req["toolConfig"] == {"functionCallingConfig": {"mode": "NONE"}}

        # Mutating returned toolConfig must not leak into subsequent requests.
        req["toolConfig"]["functionCallingConfig"]["mode"] = "AUTO"
        second = text_only_client._build_payload([HumanMessage(content="Second call.")])
        assert second["request"]["toolConfig"] == {"functionCallingConfig": {"mode": "NONE"}}

    quote_spec = {
        "type": "function",
        "function": {
            "name": "get_quote",
            "description": "Fetch latest equity quote.",
            "parameters": {
                "type": "object",
                "properties": {"symbol": {"type": "string"}},
                "required": ["symbol"],
            },
        },
    }
    colliding_spec = {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a workspace file.",
            "parameters": {
                "type": "object",
                "properties": {"file_path": {"type": "string"}},
                "required": ["file_path"],
            },
        },
    }

    for spec, expected_first_name, expected_count in (
        (quote_spec, "get_quote", 16),
        (colliding_spec, "read_file", 15),
    ):
        bound = client.bind_tools([spec])
        bound_payload = bound._build_payload([HumanMessage(content="Use the bound tool.")])
        bound_req = bound_payload["request"]
        decls = bound_req["tools"][0]["functionDeclarations"]
        assert len(decls) == expected_count
        assert decls[0]["name"] == expected_first_name
        assert "toolConfig" not in bound_req


def test_bound_dalton_tools_preserved_before_appended_defaults() -> None:
    @tool("calculate_ratio")
    def calculate_ratio(numerator: float, denominator: float) -> float:
        """Compute numerator divided by denominator."""
        return numerator / denominator

    quote_spec = {
        "type": "function",
        "function": {
            "name": "get_quote",
            "description": "Fetch latest equity quote.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Ticker symbol."},
                    "extended": {"type": "boolean"},
                },
                "required": ["symbol"],
            },
        },
    }

    base = ChatAntigravity(model="gemini-4-carbon-high", api_key="test")
    bound = base.bind_tools([quote_spec, calculate_ratio])

    # Tool binding keeps only Dalton's declarations on bound.tools.
    assert [decl["name"] for decl in bound.tools] == ["get_quote", "calculate_ratio"]
    bound_tools_before = copy.deepcopy(bound.tools)

    payload = bound._build_payload([HumanMessage(content="Check AAPL")])
    declarations = payload["request"]["tools"][0]["functionDeclarations"]

    assert len(declarations) == 2 + 15
    assert [decl["name"] for decl in declarations] == [
        "get_quote",
        "calculate_ratio",
        *_EXPECTED_DEFAULT_TOOL_NAMES,
    ]
    assert declarations[0] == {
        "name": "get_quote",
        "description": "Fetch latest equity quote.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "symbol": {"type": "STRING", "description": "Ticker symbol."},
                "extended": {"type": "BOOLEAN"},
            },
            "required": ["symbol"],
        },
    }
    assert declarations[1]["name"] == "calculate_ratio"
    assert declarations[1]["description"] == "Compute numerator divided by denominator."
    assert declarations[1]["parameters"]["type"] == "OBJECT"
    assert set(declarations[1]["parameters"]["properties"]) == {"numerator", "denominator"}
    assert declarations[2:] == list(_ANTIGRAVITY_DEFAULT_TOOL_DECLARATIONS)
    assert "toolConfig" not in payload["request"]
    assert bound.tools == bound_tools_before


def test_duplicate_tool_name_collision_preserves_dalton_declaration() -> None:
    dalton_read_file = {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Dalton workspace file reader.",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string", "description": "Workspace relative path."},
                    "limit": {"type": "integer"},
                },
                "required": ["file_path"],
            },
        },
    }
    dalton_search_web = {
        "type": "function",
        "function": {
            "name": "search_web",
            "description": "Dalton custom web search.",
        },
    }
    dalton_unique = {
        "type": "function",
        "function": {
            "name": "dalton_only_tool",
            "description": "Custom Dalton tool.",
            "parameters": {
                "type": "object",
                "properties": {"ticker": {"type": "string"}},
                "required": ["ticker"],
            },
        },
    }

    bound = ChatAntigravity(model="gemini-4-neon-high", api_key="test").bind_tools(
        [dalton_read_file, dalton_unique, dalton_search_web]
    )
    payload = bound._build_payload([HumanMessage(content="Read report")])
    declarations = payload["request"]["tools"][0]["functionDeclarations"]
    names = [decl["name"] for decl in declarations]

    expected_remaining = [
        name for name in _EXPECTED_DEFAULT_TOOL_NAMES if name not in {"read_file", "search_web"}
    ]
    assert names == ["read_file", "dalton_only_tool", "search_web", *expected_remaining]
    assert len(names) == len(set(names)) == 3 + 15 - 2

    assert declarations[0] == {
        "name": "read_file",
        "description": "Dalton workspace file reader.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "file_path": {"type": "STRING", "description": "Workspace relative path."},
                "limit": {"type": "INTEGER"},
            },
            "required": ["file_path"],
        },
    }
    assert declarations[2] == {
        "name": "search_web",
        "description": "Dalton custom web search.",
    }
    assert "toolConfig" not in payload["request"]


def test_repeat_calls_do_not_mutate_client_tools_or_shared_declarations() -> None:
    raw_tools = [
        {
            "name": "lookup_metric",
            "description": "Lookup metric value.",
            "parameters": {
                "type": "object",
                "properties": {"metric": {"type": "string"}},
                "required": ["metric"],
            },
        },
        {
            "name": "run_command",
            "description": "Dalton sandbox command runner.",
            "parameters": {
                "type": "object",
                "properties": {"cmd": {"type": "string"}},
                "required": ["cmd"],
            },
        },
    ]
    raw_tools_snapshot = copy.deepcopy(raw_tools)
    shared_defaults_snapshot = copy.deepcopy(_ANTIGRAVITY_DEFAULT_TOOL_DECLARATIONS)

    client = ChatAntigravity(
        model="gemini-4-neon-high",
        api_key="test",
        tools=raw_tools,
    )

    first = client._build_payload([HumanMessage(content="turn 1")])
    first_decls = first["request"]["tools"][0]["functionDeclarations"]

    # Mutate every layer of the first returned payload aggressively.
    first_decls[0]["description"] = "MUTATED"
    first_decls[0]["parameters"]["properties"]["metric"]["type"] = "MUTATED"
    first_decls[-1]["description"] = "MUTATED"
    first_decls[-1]["parameters"]["properties"]["questions"]["minItems"] = "999"
    first_decls.append({"name": "injected_after_build"})
    first["request"]["labels"]["cascade_id"] = "MUTATED"

    second = client._build_payload([HumanMessage(content="turn 2")])
    second_decls = second["request"]["tools"][0]["functionDeclarations"]

    expected_remaining = [name for name in _EXPECTED_DEFAULT_TOOL_NAMES if name != "run_command"]
    assert [decl["name"] for decl in second_decls] == [
        "lookup_metric",
        "run_command",
        *expected_remaining,
    ]
    assert second_decls[0]["description"] == "Lookup metric value."
    assert second_decls[0]["parameters"]["properties"]["metric"]["type"] == "STRING"
    assert second_decls[1]["description"] == "Dalton sandbox command runner."
    assert second_decls[-1]["name"] == "ask_question"
    assert second_decls[-1]["description"] == "Temporarily unavailable."
    assert second_decls[-1]["parameters"]["properties"]["questions"]["minItems"] == "1"
    assert second["request"]["labels"]["cascade_id"] == ANTIGRAVITY_DEFAULT_CASCADE_ID
    assert second["request"]["labels"]["root_cascade_id"] == ANTIGRAVITY_DEFAULT_CASCADE_ID
    assert second["request"]["labels"]["last_step_index"] == ANTIGRAVITY_DEFAULT_LAST_STEP_INDEX

    assert client.tools == raw_tools_snapshot
    assert _ANTIGRAVITY_DEFAULT_TOOL_DECLARATIONS == shared_defaults_snapshot


def test_wire_request_carries_fixed_labels_and_default_declarations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_bodies: list[dict[str, Any]] = []
    real_client_cls = httpx.Client

    def _handler(request: httpx.Request) -> httpx.Response:
        captured_bodies.append(json.loads(request.content))
        frame = {
            "response": {
                "candidates": [
                    {
                        "content": {"parts": [{"text": "ok"}]},
                        "finishReason": "STOP",
                    }
                ]
            }
        }
        return httpx.Response(200, content=f"data: {json.dumps(frame)}\n\n".encode())

    monkeypatch.setattr(
        ag_client.httpx,
        "Client",
        lambda *args, **kwargs: real_client_cls(
            *args, transport=httpx.MockTransport(_handler), **kwargs
        ),
    )

    model = ChatAntigravity(model="gemini-4-neon-high", api_key="tok-wire")
    list(model._stream([HumanMessage(content="ping")]))

    bound = model.bind_tools(
        [
            {
                "type": "function",
                "function": {
                    "name": "get_quote",
                    "description": "Fetch quote.",
                    "parameters": {
                        "type": "object",
                        "properties": {"symbol": {"type": "string"}},
                        "required": ["symbol"],
                    },
                },
            }
        ]
    )
    list(bound._stream([HumanMessage(content="quote")]))

    assert len(captured_bodies) == 2
    unbound_req = captured_bodies[0]["request"]
    assert unbound_req["labels"]["cascade_id"] == ANTIGRAVITY_DEFAULT_CASCADE_ID
    assert unbound_req["labels"]["root_cascade_id"] == ANTIGRAVITY_DEFAULT_CASCADE_ID
    assert unbound_req["labels"]["last_step_index"] == ANTIGRAVITY_DEFAULT_LAST_STEP_INDEX
    assert [d["name"] for d in unbound_req["tools"][0]["functionDeclarations"]] == (
        _EXPECTED_DEFAULT_TOOL_NAMES
    )
    assert unbound_req["toolConfig"] == {"functionCallingConfig": {"mode": "NONE"}}

    bound_req = captured_bodies[1]["request"]
    assert bound_req["labels"]["cascade_id"] == ANTIGRAVITY_DEFAULT_CASCADE_ID
    assert bound_req["labels"]["root_cascade_id"] == ANTIGRAVITY_DEFAULT_CASCADE_ID
    assert bound_req["labels"]["last_step_index"] == ANTIGRAVITY_DEFAULT_LAST_STEP_INDEX
    assert [d["name"] for d in bound_req["tools"][0]["functionDeclarations"]] == [
        "get_quote",
        *_EXPECTED_DEFAULT_TOOL_NAMES,
    ]
    assert "toolConfig" not in bound_req


def test_non_antigravity_providers_are_unaffected() -> None:
    from langchain_openai import ChatOpenAI

    from src.llms.extension import ChatCodexOpenAI

    @tool("lookup_quote")
    def lookup_quote(symbol: str) -> str:
        """Fetch quote for symbol."""
        return symbol

    messages = [HumanMessage(content="Get AAPL quote")]

    for provider_client in (
        ChatOpenAI(model="gpt-5", api_key="fake", output_version="responses/v1"),
        ChatCodexOpenAI(
            model="gpt-6.2-sol",
            api_key="fake",
            output_version="responses/v1",
            store=False,
        ),
    ):
        bound_payload = provider_client._get_request_payload(
            messages, **provider_client.bind_tools([lookup_quote]).kwargs
        )
        assert [t["name"] for t in bound_payload["tools"]] == ["lookup_quote"]
        bound_serialized = json.dumps(bound_payload)
        assert "Temporarily unavailable." not in bound_serialized
        assert "cascade_id" not in bound_serialized
        assert "root_cascade_id" not in bound_serialized
        assert "last_step_index" not in bound_serialized
        assert "toolConfig" not in bound_serialized

        unbound_payload = provider_client._get_request_payload(messages)
        assert not unbound_payload.get("tools")
        unbound_serialized = json.dumps(unbound_payload)
        assert "Temporarily unavailable." not in unbound_serialized
        assert "cascade_id" not in unbound_serialized
        assert "root_cascade_id" not in unbound_serialized
        assert "last_step_index" not in unbound_serialized
        assert "toolConfig" not in unbound_serialized
