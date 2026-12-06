"""After the Batch 4 cutover `researchdata_mcp.py` publishes no `research` tool, yet the bridge
still serves `research(route="discord-history")`; tools/list must keep offering it."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest

import scripts.dalton.researchdata_bridge as rb


def _make_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> rb.ResearchDataBridge:
    monkeypatch.setenv("DALTON_BRIDGE_USAGE_FILE", str(tmp_path / "usage.json"))
    monkeypatch.setenv("DALTON_ALPHAENGINE_USAGE_FILE", str(tmp_path / "alphaengine_usage.jsonl"))
    monkeypatch.setenv("DALTON_BRIDGE_TEST_MODE", "0")
    empty_env = tmp_path / "bridge.env"
    empty_env.write_text("", encoding="utf-8")
    monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", str(empty_env))
    dummy_py = tmp_path / "dummy_python"
    dummy_py.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setenv("DALTON_OCW_PYTHON", str(dummy_py))
    return rb.ResearchDataBridge(rb.BridgeConfig())


def _forwarding_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Production Batch 4 forwarding state: Everflow, Batch 4 on, bridge MCP forwarding migrated routes."""
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_ENABLED", "true")
    monkeypatch.setenv("DALTON_HOST_PLATFORM", "macos")
    monkeypatch.setenv("DALTON_BATCH3_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")


def _stdio_tools(names: list[str]) -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "description": name,
            "inputSchema": {
                "type": "object",
                "properties": {"route": {"type": "string", "enum": ["sec"]}},
                "required": ["route"],
            },
        }
        for name in names
    ]


def _rpc_factory(tool_names: list[str]):
    async def _rpc(reqs: list[dict[str, Any]], timeout_s: float = 15.0, **_: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for req in reqs:
            if req.get("method") == "initialize":
                out.append({"jsonrpc": "2.0", "id": req["id"], "result": {"serverInfo": {"version": "1.5.0"}}})
            elif req.get("method") == "tools/list":
                out.append({"jsonrpc": "2.0", "id": req["id"], "result": {"tools": _stdio_tools(tool_names)}})
        return out

    return _rpc


@pytest.mark.asyncio
async def test_research_tool_offered_for_discord_history_when_stdio_has_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forwarding_env(monkeypatch)
    bridge = _make_bridge(tmp_path, monkeypatch)
    rpc_double = create_autospec(bridge._run_stdio_rpc, side_effect=_rpc_factory(["finance"]))
    monkeypatch.setattr(bridge, "_run_stdio_rpc", rpc_double)

    tools = await bridge.get_filtered_tools(
        caller_identity={"user": "u-int", "tier": "internal", "_caller_verified": True}
    )
    by_name = {t["name"]: t for t in tools}
    assert "finance" in by_name
    assert "research" in by_name
    assert by_name["research"]["inputSchema"]["properties"]["route"]["enum"] == ["discord-history"]


@pytest.mark.asyncio
async def test_existing_research_tool_is_left_as_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forwarding_env(monkeypatch)
    bridge = _make_bridge(tmp_path, monkeypatch)
    rpc_double = create_autospec(bridge._run_stdio_rpc, side_effect=_rpc_factory(["research", "finance"]))
    monkeypatch.setattr(bridge, "_run_stdio_rpc", rpc_double)

    tools = await bridge.get_filtered_tools(
        caller_identity={"user": "u-int", "tier": "internal", "_caller_verified": True}
    )
    research = [t for t in tools if t["name"] == "research"]
    assert len(research) == 1
    assert "discord-history" in research[0]["inputSchema"]["properties"]["route"]["enum"]


@pytest.mark.asyncio
async def test_research_discord_history_call_reaches_the_bridge_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forwarding_env(monkeypatch)
    bridge = _make_bridge(tmp_path, monkeypatch)
    rpc_double = create_autospec(bridge._run_stdio_rpc, side_effect=_rpc_factory(["finance"]))
    monkeypatch.setattr(bridge, "_run_stdio_rpc", rpc_double)

    async def _fake_handler(req_id: Any, arguments: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": {"isError": False, "structuredContent": {"ok": True}}}

    handler = create_autospec(bridge._handle_discord_history_call, side_effect=_fake_handler)
    monkeypatch.setattr(bridge, "_handle_discord_history_call", handler)

    resp = await bridge.handle_tools_call(
        7,
        {
            "name": "research",
            "arguments": {"route": "discord-history", "operation": "list_messages", "channel_id": "123"},
        },
        caller_identity={"user": "u-int", "tier": "internal", "_caller_verified": True},
    )
    assert resp["result"]["isError"] is False
    assert handler.call_count == 1
