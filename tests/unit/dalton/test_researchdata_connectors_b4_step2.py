"""Batch 4 Step 2 acceptance & prerequisite regression test suite.

Covers:
1. Unified 3-state + rollback matrix (`b3b_steady`, `b4_forwarding`, `b4_discord_only`,
   `B4 -> b3b_steady` rollback, `cutover_mode_conflict`, `core_split_public`) driven by
   `src.dalton.capabilities.resolve_connector_cutover_state()` across:
   - `connector_transport.py` (dedicated highest priority above `DALTON_RESEARCHDATA_URL`)
   - AI Finance `_ai_finance_transport` callback + `ai_finance_access.py`
     (`:8951/mcp/alphaengine` with Bearer + verified `X-Dalton-Caller-Token` + timeout,
     working in `b4_forwarding` & `b4_discord_only`, fallback in `b3b_steady`, fail-closed on conflict)
   - `alphaengine_earnings_ai_scan.py` endpoint resolution & envelope unwrapping
   - `wiki_ingest.py` (`dalton_discord_history.research` + `b3b_steady` fallback)
   - `tmeet_minutes.py`, `richard_earnings.py`, `cn_price_fallback.py`
   - `content_assembly.py` (skills, `dalton-evidence.md`, JS workflows incl. `modeling_stages.js`)
   - Old sandbox reconnect/update (`filter_reconnectable_builtin_mcp`)
2. Tiered `call_timeout_s` in `agent_config.dalton.yaml`, data map (`sources.yaml` incl. `tmeet`,
   `builder.py`, `health.py`), `cnhk.py` probe, and `tool_guide.md.j2` + `loader.py`.
3. `migrate_automation_instructions_b4.py`: `--plan`, `--apply` + crash-retry skip + drift rollback,
   `--rollback` strictly by dual-field SHA-256 (ignoring `config_version`: schedule/name edit
   restores dual fields & preserves new schedule; instruction/additional_context edit preserves
   user's version & records in report; retry idempotent skip).
4. Prereq Item 2 (`researchdata_bridge.py` post-lock re-read of owner, journal & receipt).
5. Prereq Item 3 (`public_stdio_metrics.py` & `export_ops_status.py` missing `first_sample_at`).
6. Prereq Item 4 (`export_ops_status.py` `PermissionError` on stdio zero-baseline init).
7. Prereq Item 5 (`data_gateway.py` `http.client.IncompleteRead` on truncated HTTP error body).
8. Prereq Item 6 (Round 4 parity & 4-state matrix gaps: `cn-hk` & `estimates` full failure parity,
   `b4_discord_only` + local `:8960` execution in `b3b_steady`/rollback + `sec`/`fred`/`treasury`/`catalog`).
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import http.client
import importlib.util
import io
import json
import re
import subprocess
import sys
import time
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]

# Fake `launchctl`: only the legacy researchdata-bridge is loaded (check_bridge.sh runs its :8960 checks).
_FAKE_LAUNCHCTL_BRIDGE_LOADED = "#!/bin/sh\ncase \"$*\" in *com.dalton.researchdata-bridge*) exit 0;; esac\nexit 113\n"
SCRIPTS_DALTON = REPO_ROOT / "scripts" / "dalton"
RESEARCH_RUNTIME_SCRIPTS = SCRIPTS_DALTON / "research_runtime" / "scripts"

for _p in (str(SCRIPTS_DALTON), str(RESEARCH_RUNTIME_SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from src.dalton import capabilities as cap_mod
from src.dalton import content_assembly as ca_mod
from src.dalton import public_stdio_metrics as psm_mod
from src.dalton.autonomy.probes import cnhk as cnhk_probe
from src.dalton.capabilities import (
    CapabilityId,
    effective_capabilities,
)
from src.dalton.data_map import builder as dm_builder
from src.dalton.data_map import health as dm_health
from src.dalton.research_host.app import (
    ResearchHostConfig,
    ResearchHostRuntime,
    create_app,
)
from harness.agent.prompts.loader import PromptLoader


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _set_state_env(monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    """Configure environment variables for a named cutover state."""
    for key in (
        "APP_ENV",
        "DALTON_PROFILE",
        "DALTON_HOST_PLATFORM",
        "DALTON_BATCH4_CONNECTORS_ENABLED",
        "DALTON_BRIDGE_MCP_MODE",
        "DALTON_RESEARCH_HOST_URL",
        "DALTON_RESEARCH_HOST_BASE_URL",
        "DALTON_RESEARCH_HOST_TOKEN",
        "DALTON_RESEARCH_ADMIN_TOKEN",
        "DALTON_DISCORD_BRIDGE_MCP_URL",
        "DALTON_DISCORD_HISTORY_MCP_URL",
    ):
        monkeypatch.delenv(key, raising=False)

    if state == "core_split_public":
        monkeypatch.setenv("APP_ENV", "core")
        monkeypatch.setenv("DALTON_PROFILE", "core")
        return

    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_HOST_PLATFORM", "macos")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_BASE_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", "test-host-token-redacted")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "test-admin-token-redacted")
    monkeypatch.setenv(
        "DALTON_DISCORD_HISTORY_MCP_URL", "http://host.docker.internal:8962/mcp/discord-history"
    )

    if state in ("b3b_steady", "rollback_to_b3b"):
        monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "false")
        monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "")
    elif state == "b4_forwarding":
        monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
        monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
    elif state == "b4_discord_only":
        monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
        monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "discord_only")
    elif state == "cutover_mode_conflict":
        monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
        monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "legacy")
    else:
        raise ValueError(f"Unknown state: {state}")


# ---------------------------------------------------------------------------
# 1. Config timeouts, Data Map (incl. tmeet), cnhk probe, tool_guide.md.j2
# ---------------------------------------------------------------------------


def test_agent_config_dalton_yaml_batch4_tiered_timeouts() -> None:
    """Verify exact tiered `call_timeout_s` values in `agent_config.dalton.yaml` (§6.5)."""
    cfg = yaml.safe_load((REPO_ROOT / "agent_config.dalton.yaml").read_text(encoding="utf-8"))
    servers = {srv["name"]: srv for srv in (cfg.get("mcp") or {}).get("servers") or []}
    expected = {
        "dalton_alphaengine": 625,
        "dalton_office": 205,
        "dalton_estimates": 265,
        "dalton_cnhk": 265,
        "dalton_market_regime": 65,
        "dalton_community": 625,
        "dalton_discord_history": 90,
        "researchdata": 625,
    }
    for srv_name, timeout_s in expected.items():
        assert srv_name in servers, f"Missing MCP server in agent_config.dalton.yaml: {srv_name}"
        assert servers[srv_name].get("call_timeout_s") == timeout_s, (
            f"{srv_name} expected call_timeout_s={timeout_s}, got {servers[srv_name].get('call_timeout_s')}"
        )


def test_sources_yaml_builder_and_health_probe_routing_across_states(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Data map includes `tmeet`, maps Batch 4 servers in B4, and skips `:8960` catalog in B4."""
    sources_cfg = yaml.safe_load(
        (REPO_ROOT / "src/dalton/data_map/sources.yaml").read_text(encoding="utf-8")
    )
    catalog_routes = sources_cfg["catalog_routes"]
    assert "tmeet" in catalog_routes
    assert catalog_routes["tmeet"]["capability"] == "fund_automations"
    assert catalog_routes["estimates"]["capability"] == "estimates"
    assert catalog_routes["cn-hk"]["capability"] == "cn_hk"
    assert catalog_routes["market-regime"]["capability"] == "data_jobs"
    for comm_id in ("xueqiu", "employee", "last30days", "x-timeline"):
        assert catalog_routes[comm_id]["capability"] == "community_sources"

    # b3b_steady: Batch 4 routes probe via bridge & data map renders legacy researchdata heading
    _set_state_env(monkeypatch, "b3b_steady")
    assert dm_health.resolve_route_probe_target("alphaengine") == "bridge"
    assert dm_health.resolve_route_probe_target("tmeet") == "bridge"
    assert dm_health.resolve_route_probe_target("cn-hk") == "bridge"
    md_b3b = dm_builder.render_static_data_map_markdown(team_memory_enabled=False)
    assert "`tmeet`" in md_b3b
    assert "researchdata" in md_b3b

    # b4_forwarding / b4_discord_only: Batch 4 routes probe via research_host & map to dalton_*
    for b4_state in ("b4_forwarding", "b4_discord_only"):
        _set_state_env(monkeypatch, b4_state)
        for route_id in ("alphaengine", "transcript", "tmeet", "gcal", "estimates", "cn-hk", "market-regime", "xueqiu", "employee", "last30days", "x-timeline"):
            assert dm_health.resolve_route_probe_target(route_id) == "research_host", (
                f"{b4_state}: {route_id} must probe research_host"
            )
        spec_ae = dm_health.resolve_research_host_probe_call("alphaengine", {"operation": "auth_status"})
        assert spec_ae is not None and spec_ae[0] == "alphaengine"
        spec_cnhk = dm_health.resolve_research_host_probe_call("cn-hk", {"operation": "filings"})
        assert spec_cnhk is not None and spec_cnhk[0] == "cnhk"
        md_b4 = dm_builder.render_static_data_map_markdown(team_memory_enabled=False)
        assert "`tmeet`" in md_b4
        assert "dalton_alphaengine" in md_b4
        assert "dalton_cnhk" in md_b4
        assert "dalton_market_regime" in md_b4


def test_tool_guide_prompt_renders_across_b3b_b4_and_core(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`tool_guide.md.j2` + `loader.py` adapts cleanly across `b3b_steady`, `b4_*`, and Core."""
    loader = PromptLoader()
    dm_builder.set_turn_data_map(None)

    _set_state_env(monkeypatch, "b3b_steady")
    p_b3b = loader.get_system_prompt(role="analyst")
    assert 'macro(route="market-regime", operation="snapshot")' in p_b3b

    _set_state_env(monkeypatch, "b4_forwarding")
    p_b4 = loader.get_system_prompt(role="analyst")
    assert "dalton_market_regime.snapshot()" in p_b4

    _set_state_env(monkeypatch, "b4_discord_only")
    p_disc = loader.get_system_prompt(role="analyst")
    assert "dalton_market_regime.snapshot()" in p_disc

    _set_state_env(monkeypatch, "rollback_to_b3b")
    p_rb = loader.get_system_prompt(role="analyst")
    assert 'macro(route="market-regime", operation="snapshot")' in p_rb

    _set_state_env(monkeypatch, "core_split_public")
    p_core = loader.get_system_prompt(role="analyst")
    assert "dalton_market_regime" not in p_core
    assert "researchdata" not in p_core


@pytest.mark.asyncio
async def test_cnhk_probe_transport_three_states_and_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`src/dalton/autonomy/probes/cnhk.py` routes to `:8951/mcp/cnhk` in B4, legacy in b3b, fails closed on conflict."""
    _set_state_env(monkeypatch, "b4_forwarding")
    mode, url, tok = cnhk_probe._resolve_cnhk_probe_transport()
    assert mode == "research_host"
    assert url.endswith("/mcp/cnhk")
    assert tok == "test-host-token-redacted"
    tool_b4, args_b4 = cnhk_probe.build_cnhk_filings_request(
        ticker="00700", start="2026-10-01", end="2026-10-20", use_connector=True
    )
    assert tool_b4 == "filings"
    assert "route" not in args_b4
    assert args_b4["ticker"] == "00700"

    _set_state_env(monkeypatch, "b4_discord_only")
    mode_d, url_d, _ = cnhk_probe._resolve_cnhk_probe_transport()
    assert mode_d == "research_host" and url_d.endswith("/mcp/cnhk")

    _set_state_env(monkeypatch, "b3b_steady")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_URL", "http://127.0.0.1:8960/mcp/test-tok")
    mode_b3b, url_b3b, tok_b3b = cnhk_probe._resolve_cnhk_probe_transport()
    assert mode_b3b == "bridge"
    assert "/mcp" in url_b3b and "/mcp/cnhk" not in url_b3b
    assert tok_b3b == ""

    _set_state_env(monkeypatch, "cutover_mode_conflict")
    monkeypatch.delenv("DALTON_BRIDGE_URL", raising=False)
    monkeypatch.delenv("DALTON_RESEARCHDATA_URL", raising=False)
    res_conflict = await cnhk_probe._query_bridge_cnhk_filings(
        ticker="00700",
        start="2026-10-01",
        end="2026-10-20",
        allow_network=True,
    )
    assert res_conflict["ok"] is False
    assert res_conflict["error"] == "cutover_mode_conflict"


# ---------------------------------------------------------------------------
# 2. connector_transport.py, skill scripts, content_assembly.py, reconnect
# ---------------------------------------------------------------------------


def test_connector_transport_dedicated_highest_priority_and_b3b_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dedicated Batch 4 servers strictly beat `DALTON_RESEARCHDATA_URL`; falls back in `b3b_steady`."""
    ct = _load_module(
        "_test_ct_b4_s2",
        REPO_ROOT / "plugins/dalton/skills/dalton-conventions/scripts/connector_transport.py",
    )
    b4_cfg = tmp_path / "mcp_b4.json"
    b4_cfg.write_text(
        json.dumps(
            {
                "servers": {
                    "dalton_alphaengine": {
                        "enabled": True,
                        "tools": {
                            "search_library": {"parameters": ["query", "start", "end", "limit", "params"]},
                            "transcript": {"parameters": ["ticker", "query", "start", "end", "limit"]},
                            "auth_status": {"parameters": []},
                        },
                    },
                    "dalton_office": {
                        "enabled": True,
                        "tools": {
                            "tmeet": {"parameters": ["operation", "query", "params"]},
                            "gcal": {"parameters": ["operation", "query", "time_min", "time_max", "limit"]},
                        },
                    },
                    "dalton_estimates": {
                        "enabled": True,
                        "tools": {"consensus": {"parameters": ["ticker", "params"]}},
                    },
                    "dalton_cnhk": {
                        "enabled": True,
                        "tools": {
                            "filings": {"parameters": ["ticker", "start", "end", "limit"]},
                            "ask": {"parameters": ["query", "limit"]},
                            "quote": {"parameters": ["ticker"]},
                        },
                    },
                    "dalton_market_regime": {
                        "enabled": True,
                        "tools": {
                            "snapshot": {"parameters": []},
                            "us_topbottom": {"parameters": []},
                            "crowding": {"parameters": ["top", "order"]},
                            "cn_leverage": {"parameters": []},
                        },
                    },
                    "dalton_community": {
                        "enabled": True,
                        "tools": {
                            "xueqiu": {"parameters": ["operation", "ticker", "query", "pages"]},
                            "employee": {"parameters": ["operation", "company", "pages"]},
                            "last30days": {"parameters": ["operation", "query", "days"]},
                            "x_timeline": {"parameters": ["operation", "handle", "query", "since", "until", "count"]},
                        },
                    },
                    "dalton_discord_history": {
                        "enabled": True,
                        "tools": {
                            "research": {"parameters": ["route", "operation", "channel_id", "after", "limit"]},
                        },
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    # Even when DALTON_RESEARCHDATA_URL is set, dedicated connectors MUST win!
    monkeypatch.setenv("DALTON_RESEARCHDATA_URL", "http://127.0.0.1:8960/mcp")
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(b4_cfg))

    calls: list[tuple[str, str, dict[str, Any]]] = []

    def _fake_call(server: str, tool: str, args: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        calls.append((server, tool, dict(args)))
        return False, {"ok": True, "status": "ok", "data": {"items": []}}

    fake_mcp = type(sys)("mcp_client")
    fake_mcp.call_mcp_tool_with_error_flag = _fake_call  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mcp_client", fake_mcp)

    expected_routes = [
        ("alphaengine", "dalton_alphaengine"),
        ("transcript", "dalton_alphaengine"),
        ("tmeet", "dalton_office"),
        ("gcal", "dalton_office"),
        ("estimates", "dalton_estimates"),
        ("cn-hk", "dalton_cnhk"),
        ("market-regime", "dalton_market_regime"),
        ("xueqiu", "dalton_community"),
        ("employee", "dalton_community"),
        ("last30days", "dalton_community"),
        ("x-timeline", "dalton_community"),
        ("discord-history", "dalton_discord_history"),
    ]
    for route_id, expected_server in expected_routes:
        t = ct.resolve_connector_transport(route_id)
        assert t["mode"] == "dedicated", f"{route_id} must resolve dedicated even with DALTON_RESEARCHDATA_URL"
        assert t["server"] == expected_server

    # Exercise Batch 4 call helpers
    assert ct.call_finance_route("estimates", "consensus", {"ticker": "NVDA"})["ok"] is True
    assert calls[-1][:2] == ("dalton_estimates", "consensus")
    assert ct.call_finance_route("cn-hk", "quote", {"ticker": "00700"})["ok"] is True
    assert calls[-1][:2] == ("dalton_cnhk", "quote")
    assert ct.call_community_route("x-timeline", "tweets", {"handle": "foo"})["ok"] is True
    assert calls[-1][:2] == ("dalton_community", "x_timeline")
    assert ct.call_office_route("tmeet", "auth_status")["ok"] is True
    assert calls[-1][:2] == ("dalton_office", "tmeet")
    assert ct.call_office_route("gcal", "list_events", {"query": "NVDA"})["ok"] is True
    assert calls[-1][:2] == ("dalton_office", "gcal")
    assert ct.call_market_regime_route("snapshot")["ok"] is True
    assert calls[-1][:2] == ("dalton_market_regime", "snapshot")
    assert ct.call_discord_history({"channel_id": "123"}, operation="list_messages")["ok"] is True
    assert calls[-1][:2] == ("dalton_discord_history", "research")
    assert calls[-1][2]["route"] == "discord-history"

    # Rollback / b3b_steady: Batch 4 servers absent -> falls back cleanly to bridge / legacy
    b3b_cfg = tmp_path / "mcp_b3b.json"
    b3b_cfg.write_text(json.dumps({"servers": {"researchdata": {"enabled": True}}}), encoding="utf-8")
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(b3b_cfg))
    t_rb = ct.resolve_connector_transport("alphaengine")
    assert t_rb["mode"] == "bridge"
    monkeypatch.delenv("DALTON_RESEARCHDATA_URL", raising=False)
    t_rb_legacy = ct.resolve_connector_transport("alphaengine")
    assert t_rb_legacy["mode"] == "legacy"
    assert t_rb_legacy["server"] == "researchdata"


def test_wiki_tmeet_gcal_and_cnhk_skill_scripts_use_dedicated_connectors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`wiki_ingest.py`, `tmeet_minutes.py`, `richard_earnings.py`, `cn_price_fallback.py` use Batch 4 connectors."""
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def _record(server: str, tool: str, args: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        calls.append((server, tool, dict(args)))
        return False, {"ok": True, "status": "ok", "data": {"messages": [], "has_more": False, "price": 400.0}}

    cfg_path = tmp_path / "mcp_b4.json"
    cfg_path.write_text(
        json.dumps(
            {
                "servers": {
                    "dalton_discord_history": {
                        "enabled": True,
                        "tools": {"research": {"parameters": ["route", "operation", "channel_id", "limit"]}},
                    },
                    "dalton_office": {
                        "enabled": True,
                        "tools": {
                            "tmeet": {"parameters": ["operation"]},
                            "gcal": {"parameters": ["operation", "query"]},
                        },
                    },
                    "dalton_cnhk": {
                        "enabled": True,
                        "tools": {"quote": {"parameters": ["ticker"]}},
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(cfg_path))
    monkeypatch.delenv("DALTON_RESEARCHDATA_URL", raising=False)

    fake_mcp = type(sys)("mcp_client")
    fake_mcp.call_mcp_tool_with_error_flag = _record  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mcp_client", fake_mcp)

    # Create fake `tools.dalton_discord_history` & `tools.dalton_office`
    fake_tools = type(sys)("tools")
    fake_disc = type(sys)("tools.dalton_discord_history")
    fake_disc.research = lambda **kw: (_record("dalton_discord_history", "research", kw)[1])  # type: ignore[attr-defined]
    fake_office = type(sys)("tools.dalton_office")
    fake_office.tmeet = lambda **kw: (_record("dalton_office", "tmeet", kw)[1])  # type: ignore[attr-defined]
    fake_office.gcal = lambda **kw: (_record("dalton_office", "gcal", kw)[1])  # type: ignore[attr-defined]
    fake_tools.dalton_discord_history = fake_disc  # type: ignore[attr-defined]
    fake_tools.dalton_office = fake_office  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tools", fake_tools)
    monkeypatch.setitem(sys.modules, "tools.dalton_discord_history", fake_disc)
    monkeypatch.setitem(sys.modules, "tools.dalton_office", fake_office)

    wiki_mod = _load_module(
        "_test_wiki_ingest_b4",
        REPO_ROOT / "plugins/dalton/skills/dalton-wiki-auto-ingest/scripts/wiki_ingest.py",
    )
    res_wiki = wiki_mod.call_research(route="discord-history", operation="list_messages", channel_id="c1", limit=10)
    assert res_wiki["ok"] is True
    assert calls[-1][0] == "dalton_discord_history" and calls[-1][1] == "research"

    tmeet_mod = _load_module(
        "_test_tmeet_b4",
        REPO_ROOT / "plugins/dalton/skills/dalton-tmeet-weekly-minutes/scripts/tmeet_minutes.py",
    )
    res_tm = tmeet_mod.call_research(route="tmeet", operation="auth_status")
    assert res_tm["ok"] is True
    assert calls[-1][0] == "dalton_office" and calls[-1][1] == "tmeet"

    gcal_mod = _load_module(
        "_test_gcal_b4",
        REPO_ROOT / "plugins/dalton/skills/dalton-richard-earnings/scripts/richard_earnings.py",
    )
    res_gc = gcal_mod.call_research(route="gcal", operation="list_events", query="NVDA")
    assert res_gc["ok"] is True
    assert calls[-1][0] == "dalton_office" and calls[-1][1] == "gcal"

    cn_mod = _load_module(
        "_test_cn_price_b4",
        REPO_ROOT / "plugins/dalton/skills/dalton-stock-move/scripts/cn_price_fallback.py",
    )
    _ = cn_mod.call_cn_hk_quote("00700")
    assert calls[-1][0] == "dalton_cnhk" and calls[-1][1] == "quote"


def test_content_assembly_three_states_and_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`content_assembly.py` emits Batch 4 calls in B4, rewrites to legacy in `b3b_steady`/rollback, prunes in Core."""
    stock_move_path = REPO_ROOT / "plugins/dalton/skills/dalton-stock-move/SKILL.md"
    stock_move_raw = stock_move_path.read_text(encoding="utf-8")
    modeling_path = REPO_ROOT / "workflows/_shared/modeling_stages.js"
    modeling_raw = modeling_path.read_text(encoding="utf-8")
    evidence_path = REPO_ROOT / "plugins/dalton/agents/dalton-evidence.md"
    evidence_raw = evidence_path.read_text(encoding="utf-8")

    # b4_forwarding & b4_discord_only -> clean Batch 4 connector calls
    for b4_state in ("b4_forwarding", "b4_discord_only"):
        _set_state_env(monkeypatch, b4_state)
        caps = effective_capabilities()
        asm_sm = ca_mod.assemble_text(stock_move_raw, path=stock_move_path, capabilities=caps)
        assert "dalton_market_regime.snapshot()" in asm_sm
        assert "dalton_alphaengine.search_library(" in asm_sm
        assert "dalton_cnhk.filings(" in asm_sm
        assert "dalton_community.x_timeline(" in asm_sm
        assert "researchdata.macro(" not in asm_sm

        asm_ms = ca_mod.assemble_text(modeling_raw, path=modeling_path, capabilities=caps)
        assert "dalton_estimates.consensus(" in asm_ms
        assert "researchdata.finance(" not in asm_ms

        asm_ev = ca_mod.assemble_text(evidence_raw, path=evidence_path, capabilities=caps)
        assert "dalton_cnhk" in asm_ev and "dalton_estimates" in asm_ev

    # b3b_steady & rollback_to_b3b -> verbatim main-branch blocks
    for rb_state in ("b3b_steady", "rollback_to_b3b"):
        _set_state_env(monkeypatch, rb_state)
        caps = effective_capabilities()
        asm_sm = ca_mod.assemble_text(stock_move_raw, path=stock_move_path, capabilities=caps)
        assert 'macro(route="market-regime", operation="snapshot")' in asm_sm
        assert 'route="alphaengine"' in asm_sm and 'operation="search_library"' in asm_sm
        assert 'researchdata.finance(route="cn-hk", operation="filings"' in asm_sm
        assert "dalton_market_regime" not in asm_sm

        asm_ms = ca_mod.assemble_text(modeling_raw, path=modeling_path, capabilities=caps)
        assert 'researchdata.finance(route="estimates"' in asm_ms
        assert "dalton_estimates" not in asm_ms

    # core_split_public -> zero proprietary connectors or researchdata
    _set_state_env(monkeypatch, "core_split_public")
    core_caps = effective_capabilities()
    asm_sm_core = ca_mod.assemble_text(stock_move_raw, path=stock_move_path, capabilities=core_caps)
    for forbidden in ("dalton_alphaengine", "dalton_market_regime", "dalton_cnhk", "dalton_community", "researchdata"):
        assert forbidden not in asm_sm_core


def test_old_sandbox_reconnect_and_server_gating_three_states(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`is_mcp_server_enabled_by_capability` toggles Batch 4 commercial servers vs `researchdata`
    across cutover states while `dalton_discord_history` stays decoupled on channel-gateway gating."""
    b4_servers = (
        "dalton_alphaengine",
        "dalton_office",
        "dalton_estimates",
        "dalton_cnhk",
        "dalton_market_regime",
        "dalton_community",
    )

    _set_state_env(monkeypatch, "b3b_steady")
    assert cap_mod.is_mcp_server_enabled_by_capability("researchdata") is True
    for srv in b4_servers:
        assert cap_mod.is_mcp_server_enabled_by_capability(srv) is False
    assert cap_mod.is_mcp_server_enabled_by_capability("dalton_discord_history") is True

    for b4_state in ("b4_forwarding", "b4_discord_only"):
        _set_state_env(monkeypatch, b4_state)
        assert cap_mod.is_mcp_server_enabled_by_capability("researchdata") is False
        for srv in b4_servers:
            assert cap_mod.is_mcp_server_enabled_by_capability(srv) is True
        assert cap_mod.is_mcp_server_enabled_by_capability("dalton_discord_history") is True

    _set_state_env(monkeypatch, "rollback_to_b3b")
    assert cap_mod.is_mcp_server_enabled_by_capability("researchdata") is True
    for srv in b4_servers:
        assert cap_mod.is_mcp_server_enabled_by_capability(srv) is False
    assert cap_mod.is_mcp_server_enabled_by_capability("dalton_discord_history") is True


# ---------------------------------------------------------------------------
# 3. AI Finance `_ai_finance_transport` & `alphaengine_earnings_ai_scan.py`
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ai_finance_transport_three_states_identity_timeout_and_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_ai_finance_transport` hits `:8951/mcp/alphaengine` with signed caller token + timeout in B4 & discord_only,
    falls back to `bridge.handle_tools_call` in `b3b_steady`/rollback, and fails closed on conflict."""
    from scripts.dalton import ai_finance_access as access
    import researchdata_bridge as rb

    captured_requests: list[dict[str, Any]] = []
    secret_host_tok = "host-secret-tok-no-leak-7788"
    secret_admin_tok = "admin-secret-tok-no-leak-9900"

    async def _host_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(
            {
                "url": str(request.url),
                "headers": dict(request.headers),
                "body": body,
            }
        )
        tool_name = body["params"]["name"]
        if tool_name == "auth_status":
            structured = {"authenticated": True, "status": "ready"}
        else:
            structured = {"metadata": {}, "text": "doc-body", "complete": True, "next_offset": None}
        envelope = {
            "ok": True,
            "status": "ok",
            "executed": True,
            "data": {"isError": False, "structuredContent": structured},
        }
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "content": [{"type": "text", "text": json.dumps(envelope)}],
                    "isError": False,
                },
            },
        )

    cfg = rb.BridgeConfig()
    cfg.mcp_token = "bridge-tok"
    cfg.admin_token = secret_admin_tok
    cfg.research_host_url = "http://127.0.0.1:8951"
    cfg.research_host_token = secret_host_tok
    cfg.research_host_admin_token = secret_admin_tok
    bridge = rb.ResearchDataBridge(cfg)
    loop = asyncio.get_running_loop()
    caller = {
        "user": "u-ai-fin",
        "workspace": "ws-ai-fin",
        "thread": "th-ai-fin",
        "automation_execution_id": "exec-42",
    }

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_host_handler),
        base_url="http://127.0.0.1:8951",
    ) as fake_http:
        bridge._research_host_http = fake_http

        # A) b4_forwarding and b4_discord_only -> direct `:8951/mcp/alphaengine`
        for state in ("b4_forwarding", "b4_discord_only"):
            captured_requests.clear()
            _set_state_env(monkeypatch, state)
            transport_fn = rb._ai_finance_transport(bridge, loop, caller)
            res = await asyncio.to_thread(transport_fn, "auth_status", {}, 75.0)
            assert res["authenticated"] is True
            assert len(captured_requests) == 1
            req = captured_requests[0]
            assert req["url"].endswith("/mcp/alphaengine")
            assert req["headers"]["authorization"] == f"Bearer {secret_host_tok}"
            assert req["headers"]["x-dalton-request-timeout-ms"] == "75000"
            assert req["headers"]["x-dalton-caller-scope"] == "per-request"
            verified = rb.verify_caller_token(
                req["headers"]["x-dalton-caller-token"],
                secret_admin_tok,
            )
            assert verified is not None
            assert verified["user"] == "u-ai-fin"
            assert verified["workspace"] == "ws-ai-fin"
            assert verified["thread"] == "th-ai-fin"
            assert verified.get("run_origin") in ("automation", "interactive", "")
            # Dedicated MCP payload uses tool name directly without `route="alphaengine"`
            assert req["body"]["params"]["name"] == "auth_status"
            assert "route" not in req["body"]["params"]["arguments"]
            # Token never appears in returned business payload
            assert secret_host_tok not in json.dumps(res)
            assert secret_admin_tok not in json.dumps(res)

        # B) b3b_steady & rollback_to_b3b -> falls back to bridge.handle_tools_call
        legacy_calls: list[dict[str, Any]] = []

        async def _fake_legacy_call(
            req_id: Any,
            params: dict[str, Any],
            *,
            caller_identity: dict[str, str] | None = None,
        ) -> dict[str, Any]:
            legacy_calls.append({"params": params, "caller_identity": caller_identity})
            envelope = {
                "ok": True,
                "status": "ok",
                "executed": True,
                "data": {"isError": False, "structuredContent": {"authenticated": True, "status": "ready"}},
            }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(envelope)}],
                    "isError": False,
                },
            }

        monkeypatch.setattr(
            bridge,
            "handle_tools_call",
            create_autospec(bridge.handle_tools_call, side_effect=_fake_legacy_call),
        )
        for state in ("b3b_steady", "rollback_to_b3b"):
            legacy_calls.clear()
            captured_requests.clear()
            _set_state_env(monkeypatch, state)
            transport_fn = rb._ai_finance_transport(bridge, loop, caller)
            res = await asyncio.to_thread(transport_fn, "auth_status", {}, 60.0)
            assert res["authenticated"] is True
            assert len(captured_requests) == 0
            assert len(legacy_calls) == 1
            assert legacy_calls[0]["params"]["name"] == "research"
            assert legacy_calls[0]["params"]["arguments"]["route"] == "alphaengine"
            assert legacy_calls[0]["caller_identity"] == {
                "user": "u-ai-fin",
                "workspace": "ws-ai-fin",
                "thread": "th-ai-fin",
            }

        # C) cutover_mode_conflict -> fails closed
        _set_state_env(monkeypatch, "cutover_mode_conflict")
        transport_fn = rb._ai_finance_transport(bridge, loop, caller)
        with pytest.raises(access.AeCallError, match="cutover_mode_conflict"):
            await asyncio.to_thread(transport_fn, "auth_status", {}, 30.0)


def test_alphaengine_earnings_ai_scan_transport_config_and_unwrap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`alphaengine_earnings_ai_scan.py` resolves `:8951/mcp/alphaengine` in B4 and unwraps host envelopes."""
    ai_fin_dir = str(SCRIPTS_DALTON / "ai_finance")
    if ai_fin_dir not in sys.path:
        sys.path.insert(0, ai_fin_dir)
    scan_mod = _load_module(
        "_test_ae_scan_b4",
        REPO_ROOT / "scripts/dalton/ai_finance/alphaengine_earnings_ai_scan.py",
    )

    _set_state_env(monkeypatch, "b4_forwarding")
    cfg_b4 = scan_mod.resolve_alphaengine_transport_config()
    assert cfg_b4["url"].endswith("/mcp/alphaengine")
    assert cfg_b4["bearer_token"] == "test-host-token-redacted"

    _set_state_env(monkeypatch, "b4_discord_only")
    cfg_d = scan_mod.resolve_alphaengine_transport_config()
    assert cfg_d["url"].endswith("/mcp/alphaengine")

    _set_state_env(monkeypatch, "b3b_steady")
    cfg_explicit = scan_mod.resolve_alphaengine_transport_config(explicit_url="http://127.0.0.1:8950/mcp")
    assert cfg_explicit["url"] == "http://127.0.0.1:8950/mcp"
    assert cfg_explicit["bearer_token"] == ""
    with pytest.raises(scan_mod.TransportUnconfigured):
        scan_mod.resolve_alphaengine_transport_config()

    _set_state_env(monkeypatch, "cutover_mode_conflict")
    with pytest.raises(scan_mod.TransportUnconfigured, match="cutover_mode_conflict"):
        scan_mod.resolve_alphaengine_transport_config()

    # Unwrap `:8951/mcp/alphaengine` `{ok, data: {structuredContent}}` envelope
    unwrapped = scan_mod._unwrap_alphaengine_rpc_payload(
        {"ok": True, "data": {"isError": False, "structuredContent": {"results": [{"doc_id": "d1"}]}}}
    )
    assert unwrapped == {"results": [{"doc_id": "d1"}]}


# ---------------------------------------------------------------------------
# 4. `migrate_automation_instructions_b4.py`: plan, apply + retry + drift, digest-only rollback
# ---------------------------------------------------------------------------


class _FakeTransaction:
    def __init__(self, conn: "_FakePgConn") -> None:
        self._conn = conn
        self._snapshot: dict[str, dict[str, Any]] | None = None

    async def __aenter__(self) -> "_FakeTransaction":
        self._snapshot = copy.deepcopy(self._conn.rows)
        return self

    async def __aexit__(self, exc_type: Any, _exc: Any, _tb: Any) -> bool:
        if exc_type is not None and self._snapshot is not None:
            self._conn.rows = self._snapshot
            self._conn.rolled_back = True
        else:
            self._conn.committed += 1
        return False


class _FakeCursor:
    def __init__(self, conn: "_FakePgConn") -> None:
        self._conn = conn
        self._result: list[dict[str, Any]] = []
        self.rowcount: int = 0

    async def __aenter__(self) -> "_FakeCursor":
        return self

    async def __aexit__(self, *_args: Any) -> bool:
        return False

    async def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> None:
        q = " ".join(sql.split())
        self._conn.executed_sql.append(q)
        if q.startswith("SET TRANSACTION READ ONLY"):
            self._result = []
            self.rowcount = 0
            return
        if "FROM automations" in q and "FOR UPDATE" in q:
            assert params is not None
            auto_id, user_id = params[0], params[1]
            self._conn.lock_events.append(f"automations:{auto_id}")
            row = self._conn.rows.get(auto_id)
            if row and row.get("user_id") == user_id and row.get("deleted_at") is None:
                self._result = [copy.deepcopy(row)]
            else:
                self._result = []
            self.rowcount = len(self._result)
            return
        if q.startswith("SELECT") and "FROM automations" in q:
            if params:
                auto_id, user_id = params[0], params[1]
                row = self._conn.rows.get(auto_id)
                if row and row.get("user_id") == user_id and row.get("deleted_at") is None:
                    self._result = [copy.deepcopy(row)]
                else:
                    self._result = []
            else:
                self._result = [
                    copy.deepcopy(r)
                    for r in self._conn.rows.values()
                    if r.get("deleted_at") is None
                ]
            self.rowcount = len(self._result)
            return
        if q.startswith("UPDATE automations"):
            assert params is not None
            inst, ctx_param, cv, av, updated_by, hist_param, auto_id, user_id = params
            row = self._conn.rows.get(auto_id)
            if row and row.get("user_id") == user_id and row.get("deleted_at") is None:
                row["instruction"] = inst
                row["additional_context"] = getattr(ctx_param, "obj", ctx_param)
                row["config_version"] = cv
                row["active_version"] = av
                row["updated_by"] = updated_by
                row["audit_history"] = getattr(hist_param, "obj", hist_param)
                self.rowcount = 1
            else:
                self.rowcount = 0
            self._result = []
            return
        raise AssertionError(f"Unexpected SQL in fake DB: {q}")

    async def fetchone(self) -> dict[str, Any] | None:
        return self._result[0] if self._result else None

    async def fetchall(self) -> list[dict[str, Any]]:
        return list(self._result)


class _FakePgConn:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows: dict[str, dict[str, Any]] = {r["automation_id"]: copy.deepcopy(r) for r in rows}
        self.lock_events: list[str] = []
        self.executed_sql: list[str] = []
        self.committed: int = 0
        self.rolled_back: bool = False

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction(self)

    def cursor(self, **_kwargs: Any) -> _FakeCursor:
        return _FakeCursor(self)


def _sample_automation_row(
    auto_id: str,
    *,
    user_id: str = "u-1",
    workspace_id: str = "ws-1",
    name: str = "Daily Scan",
    instruction: str,
    additional_context: Any,
    config_version: int = 1,
    cron_expression: str = "0 9 * * 1-5",
) -> dict[str, Any]:
    return {
        "automation_id": auto_id,
        "user_id": user_id,
        "workspace_id": workspace_id,
        "name": name,
        "description": "",
        "trigger_type": "cron",
        "cron_expression": cron_expression,
        "timezone": "Asia/Shanghai",
        "instruction": instruction,
        "additional_context": additional_context,
        "llm_model": "gpt-5",
        "status": "active",
        "config_version": config_version,
        "active_version": config_version,
        "notify_storage_mode": "task_row",
        "audit_history": [],
        "created_by": user_id,
        "created_at": "2026-10-01T00:00:00+00:00",
        "deleted_at": None,
    }


@pytest.mark.asyncio
async def test_migrate_automation_instructions_b4_plan_apply_retry_drift_and_digest_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full lifecycle test for `migrate_automation_instructions_b4.py`:
    plan -> apply -> post-commit crash retry -> concurrent drift rollback ->
    digest-only rollback ignoring `config_version` (schedule edited vs instruction edited vs retry)."""
    mig = _load_module(
        "_test_mig_b4",
        REPO_ROOT / "scripts/dalton/ops/prod/migrate_automation_instructions_b4.py",
    )

    # CLI parser accepts both `--apply <plan.json>` and `--apply --plan <plan.json>`
    parsed_pos = mig._parse_cli_args(["--apply", "/tmp/p.json"])
    assert parsed_pos.apply is True and parsed_pos.plan_file == Path("/tmp/p.json")
    parsed_flag = mig._parse_cli_args(["--apply", "--plan", "/tmp/p.json"])
    assert parsed_flag.apply is True and parsed_flag.plan_file == Path("/tmp/p.json")

    rows = [
        _sample_automation_row(
            "auto-1",
            user_id="u-1",
            name="Market Regime Brief",
            instruction=(
                '先调 researchdata.macro(route="market-regime", operation="snapshot") '
                '再调 researchdata.finance(route="estimates", ticker="NVDA")'
            ),
            additional_context={
                "source_hint": 'researchdata.research(route="alphaengine", operation="search_library", query="NVDA")',
                "nested": ['community(route="x-timeline", operation="tweets", handle="alice")'],
            },
        ),
        _sample_automation_row(
            "auto-2",
            user_id="u-2",
            name="CNHK Filings Watch",
            instruction='调用 researchdata.finance(route="cn-hk", operation="filings", ticker="00700", start=S, end=E)',
            additional_context={"discord": 'research(route="discord-history", operation="list_messages", channel_id="c1")'},
        ),
        _sample_automation_row(
            "auto-3",
            user_id="u-1",
            name="Declined By Operator",
            instruction='调用 researchdata.finance(route="estimates", ticker="AAPL")',
            additional_context=None,
        ),
        _sample_automation_row(
            "auto-4",
            user_id="u-1",
            name="Left Pending By Operator",
            instruction='调用 researchdata.finance(route="estimates", ticker="MSFT")',
            additional_context=None,
        ),
        _sample_automation_row(
            "auto-5",
            user_id="u-1",
            name="Untouched Clean Task",
            instruction="调用 dalton_sec.list_filings(ticker='AAPL')",
            additional_context={"note": "already clean"},
        ),
    ]

    # 1) Read-only --plan: lists suspected refs & suggestions, never writes to DB
    fake_db = _FakePgConn(rows)
    plan_out = tmp_path / "b4-plan.json"
    plan = await mig.run_plan_command(plan_out, conn=fake_db)
    assert plan_out.exists()
    assert (plan_out.stat().st_mode & 0o777) == 0o600
    assert any(sql.startswith("SET TRANSACTION READ ONLY") for sql in fake_db.executed_sql)
    assert not any(sql.startswith("UPDATE") for sql in fake_db.executed_sql)
    assert plan["total_flagged"] == 4
    by_id = {r["automation_id"]: r for r in plan["rows"]}
    assert set(by_id.keys()) == {"auto-1", "auto-2", "auto-3", "auto-4"}
    assert all(r["decision"] == "pending" for r in plan["rows"])
    assert by_id["auto-1"]["suspected_references"]
    assert all(
        {"field", "line", "snippet"} <= set(ref.keys())
        for ref in by_id["auto-1"]["suspected_references"]
    )
    assert "dalton_market_regime.snapshot()" in by_id["auto-1"]["suggested_instruction"]
    assert 'dalton_estimates.consensus(ticker="NVDA")' in by_id["auto-1"]["suggested_instruction"]
    assert 'dalton_alphaengine.search_library(query="NVDA")' in by_id["auto-1"]["suggested_additional_context"]["source_hint"]
    assert 'dalton_community.x_timeline(operation="tweets", handle="alice")' in by_id["auto-1"]["suggested_additional_context"]["nested"][0]
    assert 'dalton_cnhk.filings(ticker="00700", start=S, end=E)' in by_id["auto-2"]["suggested_instruction"]
    assert 'dalton_discord_history.research(route="discord-history", operation="list_messages", channel_id="c1")' in by_id["auto-2"]["suggested_additional_context"]["discord"]

    async def _fake_lock_pref(uid: str, *, conn: Any, notify_storage_mode: str | None = "legacy") -> dict[str, Any]:
        conn.lock_events.append(f"user_preferences:{uid}")
        return {}

    monkeypatch.setattr(
        mig,
        "lock_and_fetch_user_preferences_for_snapshot",
        create_autospec(mig.lock_and_fetch_user_preferences_for_snapshot, side_effect=_fake_lock_pref),
    )

    # 2) Applying an unconfirmed plan (all pending) writes ZERO rows
    unconfirmed_receipt = await mig.apply_migration_plan(
        plan, archive_dir=tmp_path / "unconfirmed_snaps", conn=fake_db
    )
    assert unconfirmed_receipt["updated_count"] == 0
    assert unconfirmed_receipt["skipped_unconfirmed_count"] == 4
    assert unconfirmed_receipt["archive_path"] is None
    assert not any(sql.startswith("UPDATE") for sql in fake_db.executed_sql)

    # 3) Operator reviews & edits plan:
    #    - auto-1: adopt suggestion (decision="apply")
    #    - auto-2: hand-edit target_instruction + confirm (decision="apply")
    #    - auto-3: explicitly mark skip (decision="skip")
    #    - auto-4: leave pending (decision="pending")
    reviewed_plan = copy.deepcopy(plan)
    rev_by_id = {r["automation_id"]: r for r in reviewed_plan["rows"]}
    rev_by_id["auto-1"]["decision"] = "apply"
    rev_by_id["auto-2"]["decision"] = "apply"
    rev_by_id["auto-2"]["target_instruction"] = (
        '人工确认改写：dalton_cnhk.filings(ticker="00700", start=S, end=E, limit=20)'
    )
    rev_by_id["auto-3"]["decision"] = "skip"

    archive_dir = tmp_path / "snapshots"
    receipt1 = await mig.apply_migration_plan(reviewed_plan, archive_dir=archive_dir, conn=fake_db)
    assert receipt1["updated_count"] == 2
    assert receipt1["skipped_already_migrated_count"] == 0
    assert receipt1["skipped_drifted_count"] == 0
    assert receipt1["skipped_declined_count"] == 1
    assert receipt1["skipped_unconfirmed_count"] == 1
    assert set(receipt1["updated_automation_ids"]) == {"auto-1", "auto-2"}
    assert receipt1["skipped_declined_ids"] == ["auto-3"]
    assert receipt1["skipped_unconfirmed_ids"] == ["auto-4"]
    # Verify lock order: ALL user_preferences locked BEFORE ANY automations FOR UPDATE
    pref_indices = [i for i, e in enumerate(fake_db.lock_events) if e.startswith("user_preferences:")]
    auto_indices = [i for i, e in enumerate(fake_db.lock_events) if e.startswith("automations:")]
    assert pref_indices and auto_indices and max(pref_indices) < min(auto_indices)
    archive_path = Path(receipt1["archive_path"])
    assert archive_path.exists()
    assert (archive_path.stat().st_mode & 0o777) == 0o600
    assert fake_db.rows["auto-1"]["config_version"] == 2
    assert fake_db.rows["auto-2"]["config_version"] == 2
    assert "人工确认改写" in fake_db.rows["auto-2"]["instruction"]
    assert fake_db.rows["auto-3"]["config_version"] == 1
    assert fake_db.rows["auto-3"]["instruction"] == rows[2]["instruction"]
    assert fake_db.rows["auto-4"]["config_version"] == 1
    assert fake_db.rows["auto-4"]["instruction"] == rows[3]["instruction"]

    # 4) Post-commit crash retry: same reviewed plan reuses archive and skips already-migrated rows!
    receipt2 = await mig.apply_migration_plan(reviewed_plan, archive_dir=archive_dir, conn=fake_db)
    assert receipt2["archive_reused"] is True
    assert receipt2["updated_count"] == 0
    assert receipt2["skipped_already_migrated_count"] == 2
    assert fake_db.rows["auto-1"]["config_version"] == 2

    # 5) DB value drift handling: if DB row changed after --plan, skip drifted row & report it
    #    while applying non-drifted confirmed rows cleanly!
    drift_db = _FakePgConn(rows)
    drift_db.rows["auto-2"]["instruction"] = "运维确认前用户在库里改过的新指令"
    drift_receipt = await mig.apply_migration_plan(
        reviewed_plan, archive_dir=tmp_path / "drift_snaps", conn=drift_db
    )
    assert drift_receipt["updated_count"] == 1
    assert drift_receipt["updated_automation_ids"] == ["auto-1"]
    assert drift_receipt["skipped_drifted_count"] == 1
    drifted_entry = drift_receipt["skipped_drifted_rows"][0]
    assert drifted_entry["automation_id"] == "auto-2"
    assert drifted_entry["reason"] == "digest_mismatch"
    assert drifted_entry["instruction_matches_original"] is False
    assert drifted_entry["additional_context_matches_original"] is True
    assert drift_db.rows["auto-2"]["instruction"] == "运维确认前用户在库里改过的新指令"
    assert drift_db.rows["auto-2"]["config_version"] == 1
    assert drift_db.rows["auto-1"]["config_version"] == 2
    # Retrying after partial drift skip reuses archive cleanly
    drift_retry = await mig.apply_migration_plan(
        reviewed_plan, archive_dir=tmp_path / "drift_snaps", conn=drift_db
    )
    assert drift_retry["archive_reused"] is True
    assert drift_retry["updated_count"] == 0
    assert drift_retry["skipped_already_migrated_count"] == 1
    assert drift_retry["skipped_drifted_count"] == 1

    # 5) Rollback strictly by dual-field SHA-256 (IGNORING config_version):
    # - auto-1: user renamed task & changed cron schedule (bumping config_version 2 -> 5), did NOT edit instruction/additional_context!
    fake_db.rows["auto-1"]["name"] = "Renamed Market Brief"
    fake_db.rows["auto-1"]["cron_expression"] = "30 8 * * 1-5"
    fake_db.rows["auto-1"]["config_version"] = 5
    fake_db.rows["auto-1"]["active_version"] = 5
    fake_db.rows["auto-1"]["audit_history"].append(
        {
            "version": 5,
            "prev_version": 2,
            "restored_from_version": None,
            "actor_user_id": "u-1",
            "changed_at": "2026-11-29T05:00:00+00:00",
            "action": "update",
            "changes": {"cron_expression": "30 8 * * 1-5"},
            "snapshot": {
                "name": "Renamed Market Brief",
                "trigger_type": "cron",
                "desired_status": "active",
            },
        }
    )
    # - auto-2: user manually edited `instruction` during observation window -> MUST preserve user's version!
    fake_db.rows["auto-2"]["instruction"] = "用户自定义的新指令：不再回滚"

    archive_data = json.loads(archive_path.read_text(encoding="utf-8"))
    rb_report1 = await mig.rollback_migration_archive(
        archive_data, report_dir=archive_dir, conn=fake_db
    )
    assert rb_report1["restored_count"] == 1
    assert rb_report1["skipped_user_modified_count"] == 1
    assert rb_report1["restored_rows"][0]["automation_id"] == "auto-1"
    # auto-1: dual fields restored to archive originals, while user's new name & schedule are PRESERVED!
    assert mig.instruction_sha256(fake_db.rows["auto-1"]["instruction"]) == by_id["auto-1"]["original_instruction_sha256"]
    assert mig.additional_context_sha256(fake_db.rows["auto-1"]["additional_context"]) == by_id["auto-1"]["original_additional_context_sha256"]
    assert fake_db.rows["auto-1"]["name"] == "Renamed Market Brief"
    assert fake_db.rows["auto-1"]["cron_expression"] == "30 8 * * 1-5"
    assert fake_db.rows["auto-1"]["config_version"] == 6
    # auto-2: user version preserved & reported with automation_id, workspace_id, name, modified_fields
    assert fake_db.rows["auto-2"]["instruction"] == "用户自定义的新指令：不再回滚"
    mod_entry = rb_report1["skipped_user_modified"][0]
    assert mod_entry["automation_id"] == "auto-2"
    assert mod_entry["workspace_id"] == "ws-1"
    assert mod_entry["name"] == "CNHK Filings Watch"
    assert mod_entry["modified_fields"] == ["instruction"]
    assert Path(rb_report1["report_path"]).exists()

    # 6) Rollback crash retry: auto-1 already restored with rollback audit entry -> skipped idempotently!
    rb_report2 = await mig.rollback_migration_archive(
        archive_data, report_dir=archive_dir, conn=fake_db
    )
    assert rb_report2["restored_count"] == 0
    assert rb_report2["skipped_already_restored_count"] == 1
    assert rb_report2["skipped_user_modified_count"] == 1
    assert fake_db.rows["auto-1"]["config_version"] == 6


# ---------------------------------------------------------------------------
# 5. Prerequisite Item 2: Post-lock re-read of owner, journal & receipt
# ---------------------------------------------------------------------------


def test_prereq2_alphaengine_startup_rereads_receipt_and_owner_after_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prereq #2: if receipt is consumed while waiting for `.alphaengine.owner.lock`,
    bridge re-reads post-lock and runs WAL recovery instead of skipping it;
    if ownership changed to research_host while waiting, releases lock and enters standby."""
    import researchdata_bridge as rb

    ae_lock = rb._load_alphaengine_lock_module()

    journal_path = tmp_path / "handoff-journal.json"
    db_path = tmp_path / "ae.db"
    usage_path = tmp_path / "bridge-usage.json"

    monkeypatch.setenv("DALTON_BRIDGE_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(journal_path))
    monkeypatch.setenv("DALTON_ALPHAENGINE_CACHE_DB", str(db_path))
    monkeypatch.setenv("DALTON_BRIDGE_USAGE_FILE", str(usage_path))
    monkeypatch.setenv("DALTON_ALPHAENGINE_STRICT_OWNERSHIP", "true")

    def _write_journal(target_owner: str, op_id: str) -> None:
        journal_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "operation": "rollback_b4",
                    "operation_id": op_id,
                    "alphaengine_target_owner": target_owner,
                    "completed": False,
                }
            ),
            encoding="utf-8",
        )

    # Scenario A: receipt exists before lock acquire, but another process consumes it while waiting!
    _write_journal(ae_lock.OWNER_LEGACY_BRIDGE, "op-reread-1")
    ae_lock.write_handoff_receipt_atomic(
        db_path,
        {
            "source_owner": ae_lock.OWNER_RESEARCH_HOST,
            "target_owner": ae_lock.OWNER_LEGACY_BRIDGE,
            "operation_id": "op-reread-1",
            "handoff_ready": True,
        },
    )
    actual_receipt_path = ae_lock.resolve_alphaengine_receipt_file(db_path)

    bridge = rb.ResearchDataBridge(rb.BridgeConfig())
    real_acquire = ae_lock.AlphaEngineOwnerLock.acquire
    wal_called: list[bool] = []

    def _acquire_and_consume_receipt(self_lock: Any, *args: Any, **kwargs: Any) -> Any:
        # Simulate another starter consuming the receipt during lock wait!
        actual_receipt_path.unlink(missing_ok=True)
        return real_acquire(self_lock, *args, **kwargs)

    class _FakeCache:
        sealed = False

        def wal_recover_and_check_sync(self) -> dict[str, Any]:
            wal_called.append(True)
            return {"ok": True, "rebuilt_usage_json": False, "usage_summary": {}}

        def sync_usage_ledger_on_startup_sync(self, _usage_file: Any) -> dict[str, Any]:
            return {"ok": True}

    monkeypatch.setattr(ae_lock.AlphaEngineOwnerLock, "acquire", _acquire_and_consume_receipt)
    monkeypatch.setattr(bridge, "_get_alphaengine_search_cache", lambda: _FakeCache())

    try:
        res_a = bridge.initialize_alphaengine_on_startup(timeout_s=1.0)
        assert res_a["ok"] is True
        assert res_a["standby"] is False
        assert res_a["owner_lock_held"] is True
        assert wal_called == [True]
    finally:
        bridge.release_alphaengine_owner_lock()

    # Scenario B: target_owner switches to research_host_8951 while waiting for lock -> release & standby!
    _write_journal(ae_lock.OWNER_LEGACY_BRIDGE, "op-reread-2")

    def _acquire_and_flip_owner(self_lock: Any, *args: Any, **kwargs: Any) -> Any:
        _write_journal(ae_lock.OWNER_RESEARCH_HOST, "op-reread-2")
        return real_acquire(self_lock, *args, **kwargs)

    monkeypatch.setattr(ae_lock.AlphaEngineOwnerLock, "acquire", _acquire_and_flip_owner)
    bridge2 = rb.ResearchDataBridge(rb.BridgeConfig())
    res_b = bridge2.initialize_alphaengine_on_startup(timeout_s=1.0)
    assert res_b["standby"] is True
    assert res_b["owner_lock_held"] is False
    assert res_b["target_owner"] == ae_lock.OWNER_RESEARCH_HOST


# ---------------------------------------------------------------------------
# 6. Prerequisite Item 3: Missing `first_sample_at` must not backfill old calls
# ---------------------------------------------------------------------------


def test_prereq3_public_stdio_missing_first_sample_at_establishes_baseline_only(
    tmp_path: Path,
) -> None:
    """Prereq #3: an existing bucket lacking `first_sample_at` (legacy pre-upgrade file)
    must NOT backfill historical calls into short-observation totals."""
    from scripts.dalton.ops.prod import export_ops_status as eos

    metrics_file = tmp_path / "public_stdio_metrics.json"
    t0 = datetime(2026, 11, 29, 10, 0, 0, tzinfo=UTC)
    # Pre-existing bucket with 12 historical calls and NO `first_sample_at`
    metrics_file.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "series_id": "boot-old",
                "sources": {
                    "dalton_sec": {
                        "series_id": "boot-old",
                        "boot_id": "boot-old",
                        "requests": 12,
                        "ok": 12,
                        "failures": 0,
                        "timeouts": 0,
                        "last_sample_at": "2026-11-28T08:00:00+00:00",
                    }
                },
                "probes": {},
            }
        ),
        encoding="utf-8",
    )

    # New call written AFTER upgrade: must keep `first_sample_at` None and mark `first_sample_at_unknown=True`
    doc1 = psm_mod.record_public_stdio_call(
        "dalton_sec", ok=True, path=metrics_file, boot_id="boot-old", now=t0 + timedelta(seconds=10)
    )
    assert doc1 is not None
    sec_bucket = doc1["sources"]["dalton_sec"]
    assert sec_bucket["requests"] == 13
    assert sec_bucket.get("first_sample_at") is None
    assert sec_bucket.get("first_sample_at_unknown") is True

    live_rh_health = {
        "ok": True,
        "boot_id": "h1",
        "draining": False,
        "connector_metrics": {},
        "ingest_metrics": {},
    }
    live_lb_health = {
        "ok": True,
        "boot_id": "b1",
        "draining": False,
        "route_metrics": {},
        "legacy_forwarded_calls_by_route": {},
        "legacy_forwarded_ingests_by_target": {},
    }

    # Tick 1 (t0): observation goes live (`t_metrics_live = t0`) BEFORE `dalton_sec` bucket is observed
    # Test both `public_stdio_metrics=None` (file unreadable) AND `public_stdio_metrics={}` (zero-seeded)
    for initial_stdio in (None, {}):
        state0 = eos.update_short_observation_state(
            None,
            research_host_status=200,
            research_host_health=live_rh_health,
            legacy_bridge_status=200,
            legacy_bridge_health=live_lb_health,
            public_stdio_metrics=initial_stdio,
            now=t0,
        )
        assert state0["t_metrics_live"] is not None

        # Tick 2 (t0+30s): legacy `dalton_sec` bucket (12 prior + 1 new, missing `first_sample_at`) first appears
        # post-`t_metrics_live`. Because `first_sample_at` stayed None & `first_sample_at_unknown=True`,
        # short observation MUST ONLY establish baseline (`accumulated.requests == 0`), NEVER backfill 13!
        sources1, _ = psm_mod.load_public_stdio_metrics_document(metrics_file)
        assert isinstance(sources1, dict)
        state1 = eos.update_short_observation_state(
            state0,
            research_host_status=200,
            research_host_health=live_rh_health,
            legacy_bridge_status=200,
            legacy_bridge_health=live_lb_health,
            public_stdio_metrics=sources1,
            now=t0 + timedelta(seconds=30),
        )
        assert state1["public_stdio_sources"]["dalton_sec"]["baseline_established"] is True
        assert state1["public_stdio_sources"]["dalton_sec"]["accumulated"]["requests"] == 0

    # Tick 3 (t0+60s): 2 new calls happen -> ONLY +2 counted!
    psm_mod.record_public_stdio_call(
        "dalton_sec", ok=True, path=metrics_file, boot_id="boot-old", now=t0 + timedelta(seconds=40)
    )
    psm_mod.record_public_stdio_call(
        "dalton_sec", ok=True, path=metrics_file, boot_id="boot-old", now=t0 + timedelta(seconds=50)
    )
    sources2, _ = psm_mod.load_public_stdio_metrics_document(metrics_file)
    assert isinstance(sources2, dict)
    state2 = eos.update_short_observation_state(
        state1,
        research_host_status=200,
        research_host_health=live_rh_health,
        legacy_bridge_status=200,
        legacy_bridge_health=live_lb_health,
        public_stdio_metrics=sources2,
        now=t0 + timedelta(seconds=60),
    )
    assert state2["public_stdio_sources"]["dalton_sec"]["accumulated"]["requests"] == 2
    assert state2["public_stdio_sources"]["dalton_sec"]["accumulated"]["ok"] == 2


# ---------------------------------------------------------------------------
# 7. Prerequisite Item 4: Stdio zero-baseline PermissionError does not abort observation
# ---------------------------------------------------------------------------


def test_prereq4_stdio_baseline_permission_error_marks_unobservable_without_aborting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prereq #4: `PermissionError` creating `public_stdio_metrics.json` only marks
    public stdio as unobservable and still persists `:8951` & `:8960` observation state."""
    from scripts.dalton.ops.prod import export_ops_status as eos

    out_path = tmp_path / "short_observation_metrics.json"
    bad_stdio_path = tmp_path / "readonly" / "public_stdio_metrics.json"

    def _raise_perm(*_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError("read-only directory")

    monkeypatch.setattr(
        psm_mod,
        "ensure_public_stdio_metrics_file",
        create_autospec(psm_mod.ensure_public_stdio_metrics_file, side_effect=_raise_perm),
    )

    def _fetcher(url: str) -> tuple[int, dict[str, Any]]:
        if "8951" in url:
            return 200, {"ok": True, "boot_id": "host-1", "connector_metrics": {}, "ingest_metrics": {}}
        return 200, {
            "ok": True,
            "boot_id": "bridge-1",
            "route_metrics": {},
            "legacy_forwarded_calls_by_route": {},
            "legacy_forwarded_ingests_by_target": {},
        }

    state = eos.sample_short_observation_metrics(
        out_path,
        public_stdio_metrics_path=bad_stdio_path,
        fetcher=_fetcher,
        now=datetime(2026, 11, 29, 10, 0, 0, tzinfo=UTC),
    )
    assert out_path.exists()
    assert state["public_stdio_observable"] is False
    assert state["public_stdio_unobservable_reason"] == "baseline_init_failed:PermissionError"
    assert state["services"]["research_host_8951"]["http_200_samples"] == 1
    assert state["services"]["legacy_bridge_8960"]["http_200_samples"] == 1


# ---------------------------------------------------------------------------
# 8. Prerequisite Item 5: Truncated HTTP error body (`IncompleteRead`) in `data_gateway.py`
# ---------------------------------------------------------------------------


def test_prereq5_data_gateway_incomplete_read_on_error_body_preserves_prior_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prereq #5: `http.client.IncompleteRead` when reading a truncated HTTP error body
    must not escape `fetch_transcripts`; page 2 fails gracefully and page 1 results survive."""
    import data_gateway as dg

    class _TruncatedHttpError(urllib.error.HTTPError):
        def read(self, _amt: int = -1) -> bytes:
            raise http.client.IncompleteRead(b'{"error":"upstream truncated', 100)

    class _OkResp(io.BytesIO):
        status = 200

        def __enter__(self) -> "_OkResp":
            return self

        def __exit__(self, *_args: Any) -> bool:
            return False

    call_idx = [0]

    class _FakeOpener:
        def open(self, req: Any, timeout: float = 30.0) -> Any:
            call_idx[0] += 1
            if call_idx[0] == 1:
                payload = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "isError": False,
                        "structuredContent": {
                            "results": [
                                {
                                    "doc_id": "ae-doc-1",
                                    "title": "NVIDIA Q3 2026 Earnings Call Transcript",
                                    "publish_time": "2026-10-20",
                                    "sources": ["Company Call"],
                                    "type_name": "业绩说明会",
                                }
                            ],
                            "has_more": True,
                            "cursor": "next-cursor-2",
                        },
                    },
                }
                return _OkResp(json.dumps(payload).encode("utf-8"))
            raise _TruncatedHttpError(
                url="http://127.0.0.1:8950/mcp",
                code=502,
                msg="Bad Gateway",
                hdrs=None,
                fp=None,
            )

    monkeypatch.setattr(dg.urllib.request, "build_opener", lambda *_a, **_kw: _FakeOpener())
    monkeypatch.setattr(dg, "_ticker_company_name", lambda _t: "NVIDIA")

    reg = {
        "routes": [
            {
                "id": "alphaengine",
                "endpoint": "http://127.0.0.1:8950/mcp",
                "operations": {
                    "search_library": {"mcp_tool": "search_library"},
                },
            }
        ]
    }
    args = SimpleNamespace(
        ticker="NVDA",
        query="NVIDIA",
        start="2026-01-01",
        end="2026-10-30",
        limit=5,
        timeout=30,
        params={},
    )
    res = dg.fetch_transcripts(reg, args, fallback_cmd="fallback")
    assert res["ok"] is True
    assert res["status"] == "partial"
    assert len(res["data"]["transcripts"]) == 1
    assert res["data"]["transcripts"][0]["doc_id"] == "ae-doc-1"
    assert res["data"]["coverage"]["complete"] is False
    assert res["data"]["coverage"]["pages_scanned"] == 2
    assert len(res["page_errors"]) == 1
    assert res["page_errors"][0]["page"] == 2


# ---------------------------------------------------------------------------
# 9. Prerequisite Item 6: R4 financial failure parity & full 4-state route matrix
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prereq6_r4_financial_failure_full_parity_cnhk_and_estimates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prereq #6 (R4 gap at b4_r3:1134): verify full failure response fields
    (`ok`, `status`, `error_code`, `error_category`, `hint`, `error` redaction)
    between legacy bridge and `:8951` host connectors for BOTH `cn-hk` and `estimates`."""
    import data_gateway as dg
    import researchdata_bridge as rb
    import subprocess
    from scripts.dalton.research_runtime.host_connectors import cnhk as cnhk_conn_mod
    from scripts.dalton.research_runtime.host_connectors import estimates as est_conn_mod

    secret = "SECRET_CANARY_FIN_FAIL_8822"
    real_popen = subprocess.Popen
    bridge = rb.ResearchDataBridge(rb.BridgeConfig())
    cnhk_conn = cnhk_conn_mod.CnHkConnector()
    est_conn = est_conn_mod.EstimatesConnector()

    async def _run_pair(
        *,
        route_id: str,
        tool_name: str,
        op_name: str,
        args: dict[str, Any],
        stdout_obj: dict[str, Any],
        stderr_str: str,
        host_conn: Any,
        cap_id: CapabilityId,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        raw_out_str = json.dumps(stdout_obj, ensure_ascii=False)
        raw_out = raw_out_str.encode("utf-8")
        raw_err = stderr_str.encode("utf-8")

        class _FakeProc:
            returncode = 1

            def communicate(self, timeout: float | None = None) -> tuple[str, str]:
                return raw_out_str, stderr_str

            def poll(self) -> int:
                return 1

        monkeypatch.setattr(
            dg.subprocess,
            "Popen",
            create_autospec(real_popen, return_value=_FakeProc()),
        )

        async def _stdio_via_dg(reqs: list[dict[str, Any]], **_kw: Any) -> list[dict[str, Any]]:
            req_id = reqs[0].get("id", 1) if reqs else 1
            gw_out = dg.execute(
                ["python3", "stub.py"],
                timeout=10,
                route_id=route_id,
                ticker=str(args.get("ticker") or ""),
            )
            return [
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(gw_out, ensure_ascii=False)}],
                        "structuredContent": gw_out,
                        "isError": not bool(gw_out.get("ok")),
                    },
                }
            ]

        async def _fake_exec(*_a: Any, **_kw: Any) -> tuple[int, bytes, bytes]:
            return (1, raw_out, raw_err)

        monkeypatch.setattr(bridge, "_run_stdio_rpc", _stdio_via_dg)
        host_conn._runner = _fake_exec

        legacy_args = {"route": route_id, "operation": op_name, **args}
        old_rpc = await bridge.handle_tools_call(
            1, {"name": tool_name, "arguments": legacy_args}
        )
        old_res = old_rpc["result"]["structuredContent"]
        new_res = await host_conn.call_tool(op_name, args, active_caps=frozenset({cap_id}))
        return old_res, new_res

    # 1) cn-hk quote full failure
    old_cnhk, new_cnhk = await _run_pair(
        route_id="cn-hk",
        tool_name="finance",
        op_name="quote",
        args={"ticker": "00700"},
        stdout_obj={
            "ok": False,
            "error": f"quote failed Bearer {secret}",
            "error_code": "upstream_error",
            "hint": "稍后重试或改用公开行情工具",
        },
        stderr_str=f"token={secret}",
        host_conn=cnhk_conn,
        cap_id=CapabilityId.CN_HK,
    )
    for field in ("ok", "status", "error_code", "data"):
        assert new_cnhk.get(field) == old_cnhk.get(field), f"cn-hk quote fail mismatch on {field}"
    assert new_cnhk["ok"] is False
    assert str(new_cnhk.get("error") or "") in str(old_cnhk.get("error") or "")
    assert bool(old_cnhk.get("hint"))
    assert secret not in json.dumps(new_cnhk, ensure_ascii=False)
    assert secret not in json.dumps(old_cnhk, ensure_ascii=False)

    # 2) estimates consensus full failure
    old_est, new_est = await _run_pair(
        route_id="estimates",
        tool_name="finance",
        op_name="consensus",
        args={"ticker": "NVDA"},
        stdout_obj={
            "ok": False,
            "error": f"yahoo timeout token={secret}",
            "error_code": "upstream_unavailable",
            "hint": "检查 Yahoo Finance 连通性后重试",
        },
        stderr_str=f"Authorization: Bearer {secret}",
        host_conn=est_conn,
        cap_id=CapabilityId.ESTIMATES,
    )
    for field in ("ok", "status", "error_code", "data"):
        assert new_est.get(field) == old_est.get(field), f"estimates fail mismatch on {field}"
    assert new_est["ok"] is False
    assert str(new_est.get("error") or "") in str(old_est.get("error") or "")
    assert bool(old_est.get("hint"))
    assert secret not in json.dumps(new_est, ensure_ascii=False)
    assert secret not in json.dumps(old_est, ensure_ascii=False)


@pytest.mark.asyncio
async def test_prereq6_r4_full_4state_matrix_discord_only_and_local_b3b_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prereq #6 (R4 gaps at b4_r3:1862, :1897):
    Exercises real `:8960` bridge & `:8951` research-host across ALL 4 states
    (`b3b_steady`, `b4_forwarding`, `b4_discord_only`, `rollback_to_b3b`), verifying:
    - `b4_discord_only`: all 18 migrated MCP routes return `bridge_mcp_discord_only`,
      both ingest routes return `route_migrated`, `discord-history` still succeeds locally,
      direct `:8951/mcp/<connector>` still succeeds;
    - `b3b_steady` & rollback: Batch 4 routes actually execute locally on `:8960`;
    - `sec`/`fred`/`treasury`/`catalog` structured rejection in `b4_forwarding` & `b4_discord_only`."""
    import researchdata_bridge as rb

    all_18_migrated: list[tuple[str, str, dict[str, Any]]] = [
        # 6 Batch 3b routes + sales-mail alias (7)
        ("guidepoint", "research", {"route": "guidepoint", "operation": "search_library", "query": "ai"}),
        ("company-wiki", "research", {"route": "company-wiki", "operation": "search", "query": "ai"}),
        ("sales-notes", "research", {"route": "sales-notes", "operation": "search", "query": "ai"}),
        ("sales-mail", "research", {"route": "sales-mail", "operation": "search", "query": "ai"}),
        ("tmtb", "research", {"route": "tmtb", "operation": "search", "query": "ai"}),
        ("funda-ai", "research", {"route": "funda-ai", "operation": "search", "query": "ai"}),
        ("all", "research", {"route": "all", "operation": "search", "query": "ai"}),
        # 11 Batch 4 routes
        ("alphaengine", "research", {"route": "alphaengine", "operation": "auth_status"}),
        ("transcript", "research", {"route": "transcript", "ticker": "NVDA"}),
        ("tmeet", "research", {"route": "tmeet", "operation": "auth_status"}),
        ("gcal", "research", {"route": "gcal", "operation": "health_check"}),
        ("estimates", "finance", {"route": "estimates", "ticker": "NVDA"}),
        ("cn-hk", "finance", {"route": "cn-hk", "operation": "quote", "ticker": "00700"}),
        ("market-regime", "macro", {"route": "market-regime", "operation": "snapshot"}),
        ("xueqiu", "community", {"route": "xueqiu", "operation": "posts", "ticker": "00700"}),
        ("employee", "community", {"route": "employee", "operation": "summary", "company": "Acme"}),
        ("last30days", "community", {"route": "last30days", "operation": "search", "query": "ai"}),
        ("x-timeline", "community", {"route": "x-timeline", "operation": "tweets", "handle": "alice"}),
    ]
    b4_only = all_18_migrated[7:]
    public_rejected_in_b4: list[tuple[str, dict[str, Any]]] = [
        ("finance", {"route": "sec", "operation": "list-filings", "ticker": "AAPL"}),
        ("macro", {"route": "fred", "series": "CPIAUCSL", "start": "2026-01-01", "end": "2026-02-01"}),
        ("macro", {"route": "treasury", "operation": "treasury", "dataset": "tga"}),
        ("catalog", {}),
    ]

    # Build a minimal `:8951` research host app with stubbed connector verifying direct `:8951` stays up in discord_only
    class _StubAlphaConnector:
        route_id = "alphaengine"
        server_name = "dalton_alphaengine"
        required_capabilities = (CapabilityId.ALPHAENGINE,)
        require_all_capabilities = False
        external_readable = True

        def list_tools(self) -> list[dict[str, Any]]:
            return [{"name": "auth_status", "description": "stub", "inputSchema": {"type": "object"}}]

        async def call_tool(
            self,
            tool_name: str,
            arguments: dict[str, Any],
            *,
            active_caps: frozenset[CapabilityId],
            caller_key: str = "anonymous",
        ) -> dict[str, Any]:
            return {"ok": True, "status": "ok", "data": {"authenticated": True, "tool": tool_name}}

    host_cfg = ResearchHostConfig(
        data_root=tmp_path / "host_data",
        mcp_token="host-mcp-tok-4state",
        admin_token="host-admin-tok-4state",
    )
    host_rt = ResearchHostRuntime(host_cfg, capabilities_provider=effective_capabilities)
    host_rt.registry.register_connector(_StubAlphaConnector())  # type: ignore[arg-type]
    host_app = create_app(host_cfg, runtime=host_rt)

    for state_name in ("b3b_steady", "b4_forwarding", "b4_discord_only", "rollback_to_b3b"):
        _set_state_env(monkeypatch, state_name)
        state_cache_dir = tmp_path / f"cache_{state_name}"
        state_cache_dir.mkdir(parents=True, exist_ok=True)
        ae_cache_db = state_cache_dir / "alphaengine_cache.sqlite"
        monkeypatch.setenv("DALTON_BRIDGE_CACHE_DIR", str(state_cache_dir))
        monkeypatch.setenv("DALTON_ALPHAENGINE_CACHE_DB", str(ae_cache_db))
        monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(state_cache_dir / "ownership.json"))
        monkeypatch.setenv("DALTON_BRIDGE_USAGE_FILE", str(state_cache_dir / "usage.jsonl"))
        bcfg = rb.BridgeConfig()
        bcfg.mcp_token = "bridge-tok"
        bcfg.admin_token = "bridge-admin-tok"
        bcfg.research_host_url = "http://127.0.0.1:8951"
        bcfg.research_host_token = "host-mcp-tok-4state"
        bcfg.research_host_admin_token = "host-admin-tok-4state"
        bcfg.cache_dir = state_cache_dir
        bcfg.alphaengine_cache_db = ae_cache_db
        bridge = rb.ResearchDataBridge(bcfg)
        # Stub local handlers so we verify REAL local execution in b3b_steady/rollback & discord-history in all states
        local_executed: list[str] = []

        def _ok_rpc(req_id: Any, payload: dict[str, Any]) -> dict[str, Any]:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload)}],
                    "structuredContent": payload,
                    "isError": False,
                },
            }

        async def _stub_discord(req_id: Any, _args: dict[str, Any], _timeout: int) -> dict[str, Any]:
            local_executed.append("discord-history")
            return _ok_rpc(req_id, {"ok": True, "status": "ok", "data": {"messages": []}})

        async def _stub_tmeet(req_id: Any, _args: dict[str, Any], _timeout: int) -> dict[str, Any]:
            local_executed.append("tmeet")
            return _ok_rpc(req_id, {"ok": True, "status": "ok", "data": {"local": "tmeet"}})

        async def _stub_gcal(req_id: Any, _args: dict[str, Any], _timeout: int, **_kw: Any) -> dict[str, Any]:
            local_executed.append("gcal")
            return _ok_rpc(req_id, {"ok": True, "status": "ok", "data": {"local": "gcal"}})

        async def _stub_mr(_args: dict[str, Any]) -> dict[str, Any]:
            local_executed.append("market-regime")
            return {"ok": True, "status": "ok", "data": {"local": "market-regime"}}

        async def _stub_comm(req_id: Any, route: str, _args: dict[str, Any], _timeout: int, **_kw: Any) -> dict[str, Any]:
            local_executed.append(route)
            return _ok_rpc(req_id, {"ok": True, "status": "ok", "data": {"local": route}})

        async def _stub_stdio(reqs: list[dict[str, Any]], **_kw: Any) -> list[dict[str, Any]]:
            req = reqs[0] if reqs else {}
            r_id = str(((req.get("params") or {}).get("arguments") or {}).get("route") or "")
            local_executed.append(r_id)
            return [_ok_rpc(req.get("id", 1), {"ok": True, "status": "ok", "data": {"local": r_id}})]

        monkeypatch.setattr(bridge, "_handle_discord_history_call", _stub_discord)
        monkeypatch.setattr(bridge, "_handle_tmeet_call", _stub_tmeet)
        monkeypatch.setattr(bridge, "_handle_gcal_call", _stub_gcal)
        monkeypatch.setattr(bridge, "_handle_market_regime", _stub_mr)
        monkeypatch.setattr(bridge, "_handle_community_call", _stub_comm)
        monkeypatch.setattr(bridge, "_run_stdio_rpc", _stub_stdio)

        # 1) `discord-history` MUST succeed locally on `:8960` in ALL 4 states!
        internal_cid = {"_caller_verified": True, "user": "u-int", "workspace": "ws-1", "thread": "th-1", "tier": "internal"}
        resp_disc = await bridge.handle_tools_call(
            1,
            {"name": "research", "arguments": {"route": "discord-history", "operation": "list_messages", "channel_id": "1"}},
            caller_identity=internal_cid,
        )
        assert resp_disc["result"]["structuredContent"]["ok"] is True, f"{state_name}: discord-history must succeed"
        assert "discord-history" in local_executed

        if state_name == "b4_discord_only":
            # 2a) ALL 18 migrated MCP routes return `bridge_mcp_discord_only` on `:8960`
            for idx, (label, tname, targs) in enumerate(all_18_migrated, start=10):
                r = await bridge.handle_tools_call(idx, {"name": tname, "arguments": targs})
                sc = r["result"]["structuredContent"]
                assert sc["ok"] is False and sc["error_code"] == "bridge_mcp_discord_only", (
                    f"b4_discord_only: {label} expected bridge_mcp_discord_only, got {sc}"
                )
            # 2b) Both admin ingest routes return `route_migrated`
            cw, pw = await bridge.handle_wiki_ingest({"title": "t"})
            cs, ps = await bridge.handle_sales_notes_ingest({"title": "t"})
            assert cw == 410 and pw.get("error_code") == "route_migrated"
            assert cs == 410 and ps.get("error_code") == "route_migrated"
            # 2c) `sec`/`fred`/`treasury`/`catalog` rejected with `bridge_mcp_discord_only`
            for idx, (tname, targs) in enumerate(public_rejected_in_b4, start=50):
                r = await bridge.handle_tools_call(idx, {"name": tname, "arguments": targs})
                sc = r["result"]["structuredContent"]
                assert sc["ok"] is False and sc["error_code"] == "bridge_mcp_discord_only"
            # 2d) Direct `:8951/mcp/alphaengine` still succeeds!
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=host_app),
                base_url="http://127.0.0.1:8951",
            ) as client:
                direct = await client.post(
                    "/mcp/alphaengine",
                    headers={"Authorization": "Bearer host-mcp-tok-4state"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "auth_status", "arguments": {}}},
                )
                assert direct.status_code == 200
                assert direct.json()["result"]["structuredContent"]["ok"] is True

        elif state_name == "b4_forwarding":
            # `sec`/`fred`/`treasury`/`catalog` return structured rejection in `b4_forwarding`
            for idx, (tname, targs) in enumerate(public_rejected_in_b4, start=70):
                r = await bridge.handle_tools_call(idx, {"name": tname, "arguments": targs})
                sc = r["result"]["structuredContent"]
                assert sc["ok"] is False, f"b4_forwarding: {tname}/{targs} must be rejected: {sc}"
                assert sc.get("error_code") in ("route_migrated", "catalog_retired", "route_retired")

        else:
            # `b3b_steady` and `rollback_to_b3b`: ACTUALLY invoke all 11 Batch 4 routes locally on `:8960`!
            local_executed.clear()
            for idx, (label, tname, targs) in enumerate(b4_only, start=100):
                r = await bridge.handle_tools_call(
                    idx,
                    {"name": tname, "arguments": targs},
                    caller_identity=internal_cid,
                )
                sc = r["result"]["structuredContent"]
                assert sc["ok"] is True, f"{state_name}: local B4 route {label} failed: {sc}"
                assert label in local_executed, f"{state_name}: {label} did not execute locally on :8960"


# ---------------------------------------------------------------------------
# R2 Review Fixes (Items 1-10)
# ---------------------------------------------------------------------------


def test_r2_item1_content_assembly_python_examples_compile_and_match_mounted_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 1: Every rendered Python code example in Mark, AI App, and Daily Filing Alert
    compiles cleanly with `compile()` in all cutover states AND only imports/calls servers
    actually mounted in that cutover state."""
    import ast
    from src.dalton.capabilities import is_mcp_server_enabled_by_capability

    target_skills = (
        REPO_ROOT / "plugins/dalton/skills/dalton-mark-weekly-newenergy/SKILL.md",
        REPO_ROOT / "plugins/dalton/skills/dalton-ai-app-weekly-monitor/SKILL.md",
        REPO_ROOT / "plugins/dalton/skills/dalton-daily-filing-alert/SKILL.md",
    )
    py_block_re = re.compile(r"```python\n(.*?)```", re.DOTALL)
    known_mcp_servers = {
        "researchdata",
        "dalton_sec",
        "dalton_macro",
        "dalton_company_wiki",
        "dalton_research_all",
        "dalton_guidepoint",
        "dalton_sales_notes",
        "dalton_tmtb",
        "dalton_funda_ai",
        "dalton_alphaengine",
        "dalton_office",
        "dalton_estimates",
        "dalton_cnhk",
        "dalton_market_regime",
        "dalton_community",
        "dalton_discord_history",
    }

    for state_name in ("b3b_steady", "b4_forwarding", "b4_discord_only", "rollback_to_b3b"):
        _set_state_env(monkeypatch, state_name)
        caps = effective_capabilities()
        for skill_path in target_skills:
            raw = skill_path.read_text(encoding="utf-8")
            rendered = ca_mod.assemble_text(raw, path=skill_path, capabilities=caps)
            assert "DALTON_CAP" not in rendered
            blocks = py_block_re.findall(rendered)
            assert blocks, f"Expected Python examples in {skill_path}"
            referenced_servers: set[str] = set()
            for idx, code in enumerate(blocks):
                # Must compile with zero SyntaxError (catches broken text replacements!)
                compile(code, f"{skill_path.name}[{state_name}][{idx}]", "exec")
                tree = ast.parse(code)
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom):
                        mod = node.module or ""
                        if mod == "tools":
                            for alias in node.names:
                                if alias.name in known_mcp_servers:
                                    referenced_servers.add(alias.name)
                        elif mod.startswith("tools."):
                            srv = mod.split(".", 1)[1].split(".", 1)[0]
                            if srv in known_mcp_servers:
                                referenced_servers.add(srv)
                    elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                        if node.value.id in known_mcp_servers:
                            referenced_servers.add(node.value.id)
            for srv in referenced_servers:
                assert is_mcp_server_enabled_by_capability(srv, capabilities=caps), (
                    f"{skill_path.name} in {state_name} references unmounted server {srv!r}"
                )
            if state_name in ("b3b_steady", "rollback_to_b3b"):
                assert "dalton_alphaengine" not in referenced_servers
                assert "dalton_cnhk" not in referenced_servers
            else:
                assert "researchdata" not in referenced_servers


def test_r2_item2_weekly_plan_scripts_output_cutover_aware_json(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Item 2: Weekly plan scripts emit legacy main-branch JSON in `b3b_steady`/rollback
    and Batch 4 JSON in `b4_forwarding`/`b4_discord_only` (and by workspace MCP config)."""
    import argparse
    import datetime as dt

    ccw = _load_module(
        "_r2_ccw",
        REPO_ROOT / "plugins/dalton/skills/dalton-china-consumer-weekly/scripts/china_consumer_weekly.py",
    )
    gcw = _load_module(
        "_r2_gcw",
        REPO_ROOT / "plugins/dalton/skills/dalton-global-consumer-weekly/scripts/global_consumer_weekly.py",
    )
    hrw = _load_module(
        "_r2_hrw",
        REPO_ROOT / "plugins/dalton/skills/dalton-humanoid-robot-weekly/scripts/humanoid_robot_weekly.py",
    )
    tob = _load_module(
        "_r2_tob",
        REPO_ROOT / "plugins/dalton/skills/dalton-tob-industry-weekly/scripts/tob_industry_weekly.py",
    )
    mw_scripts = str(REPO_ROOT / "plugins/dalton/skills/dalton-mark-weekly-newenergy/scripts")
    if mw_scripts not in sys.path:
        sys.path.insert(0, mw_scripts)
    mw = _load_module(
        "_r2_mw",
        REPO_ROOT / "plugins/dalton/skills/dalton-mark-weekly-newenergy/scripts/mark_weekly.py",
    )

    # Create two workspace MCP config files: b3b_steady (researchdata only) vs Batch 4 mounted
    b3b_cfg = tmp_path / "mcp_b3b.json"
    b3b_cfg.write_text(json.dumps({"servers": {"researchdata": {"enabled": True}}}), encoding="utf-8")
    b4_cfg = tmp_path / "mcp_b4.json"
    b4_cfg.write_text(
        json.dumps(
            {
                "servers": {
                    "dalton_alphaengine": {"enabled": True},
                    "dalton_cnhk": {"enabled": True},
                    "dalton_community": {"enabled": True},
                    "dalton_sec": {"enabled": True},
                }
            }
        ),
        encoding="utf-8",
    )

    # Stub lightweight workspace lookups for china_consumer_weekly & global_consumer_weekly
    monkeypatch.setattr(ccw, "load_prices", lambda _sym: [])
    monkeypatch.setattr(ccw, "latest_common_date", lambda _syms: "2026-11-27")
    monkeypatch.setattr(
        gcw,
        "build_index",
        lambda _as_of: {
            "subsectors": [],
            "as_of_anchor": "2026-11-27",
            "requested_as_of": "2026-11-27",
            "price_as_of": "2026-11-27",
            "holiday_note": "",
            "missing_count": 0,
            "market_as_of": {},
        },
    )
    monkeypatch.setattr(gcw, "read_checkpoints", lambda: [])

    for state_name, cfg_path, expect_b4 in (
        ("b3b_steady", b3b_cfg, False),
        ("b4_forwarding", b4_cfg, True),
        ("b4_discord_only", b4_cfg, True),
        ("rollback_to_b3b", b3b_cfg, False),
        # Also test cutover-env fallback with NO workspace MCP config on disk
        ("b3b_steady", tmp_path / "missing.json", False),
        ("b4_forwarding", tmp_path / "missing.json", True),
    ):
        _set_state_env(monkeypatch, state_name)
        monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(cfg_path))

        # 1. china_consumer_weekly cmd_plan
        ccw.cmd_plan(argparse.Namespace(as_of="2026-11-27", json=True))
        ccw_out = json.loads(capsys.readouterr().out)
        lanes = {row["lane"]: row for row in ccw_out["lanes"]}
        if expect_b4:
            assert lanes["AlphaEngine 卖方点评与路演纪要"]["tool"] == "dalton_alphaengine.search_library"
            assert lanes["公司公告与业绩"]["tool"] == "dalton_cnhk.filings"
            assert lanes["社区与渠道"]["tool"] == "dalton_community.xueqiu"
        else:
            assert lanes["AlphaEngine 卖方点评与路演纪要"]["tool"] == "research"
            assert 'route="alphaengine"' in lanes["AlphaEngine 卖方点评与路演纪要"]["call"]
            assert lanes["公司公告与业绩"]["tool"] == "finance"
            assert 'route="cn-hk"' in lanes["公司公告与业绩"]["call"]
            assert lanes["社区与渠道"]["tool"] == "community"
            assert 'route="xueqiu"' in lanes["社区与渠道"]["call"]

        # 2. mark_weekly build_plan (both get_document AND all 81 alphaengine search items)
        mw_plan = mw.build_plan(dt.date(2026, 11, 27))
        gd = mw_plan["get_document"]
        first_ae = mw_plan["alphaengine"][0]["call"]
        assert len(mw_plan["alphaengine"]) == 81
        if expect_b4:
            assert gd["server"] == "dalton_alphaengine"
            assert gd["tool"] == "get_document"
            assert "arguments" in gd and "call" not in gd
            assert first_ae["server"] == "dalton_alphaengine"
            assert first_ae["tool"] == "search_library"
            assert "arguments" in first_ae and "route" not in first_ae
        else:
            assert "call" in gd and "server" not in gd
            assert gd["call"]["route"] == "alphaengine"
            assert gd["call"]["operation"] == "get_document"
            assert first_ae["route"] == "alphaengine"
            assert first_ae["operation"] == "search_library"
            assert "server" not in first_ae

        # 3. global_consumer_weekly cmd_plan
        gcw.cmd_plan(argparse.Namespace(as_of="2026-11-27", focus=3))
        gcw_out = json.loads(capsys.readouterr().out)
        next_joined = "\n".join(gcw_out["next"])
        if expect_b4:
            assert "dalton_alphaengine.search_library(" in next_joined
            assert "dalton_community.last30days(" in next_joined
            assert "dalton_sec.list_filings(" in next_joined
        else:
            assert 'research(route="alphaengine"' in next_joined
            assert 'community(route="last30days"' in next_joined
            assert 'finance(route="sec"' in next_joined

        # 4. humanoid_robot_weekly build_plan
        hrw_plan = hrw.build_plan("2026-11-27", 7)
        first_x = hrw_plan["tool_calls"]["x_timeline"][0]
        if expect_b4:
            assert first_x["connector"] == "dalton_community"
            assert first_x["tool"] == "x_timeline"
            assert "route" not in first_x
        else:
            assert first_x["route"] == "x-timeline"
            assert "connector" not in first_x

        # 5. tob_industry_weekly _network_probe
        probe_detail = tob._network_probe()["detail"]
        if expect_b4:
            assert "dalton_cnhk" in probe_detail
        else:
            assert "finance" in probe_detail and "dalton_cnhk" not in probe_detail


@pytest.mark.asyncio
async def test_r2_item3_migrate_automation_cli_sync_pool_native_uuid_and_precommit_report(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Item 3: CLI opens/closes sync `get_or_create_pool()` cleanly, serializes native `uuid.UUID`
    columns across all 3 modes + post-commit reruns, and validates rollback report before commit."""
    import uuid
    from contextlib import asynccontextmanager

    mig = _load_module(
        "_r2_mig_item3",
        REPO_ROOT / "scripts/dalton/ops/prod/migrate_automation_instructions_b4.py",
    )

    auto_uuid = uuid.uuid4()
    user_uuid = uuid.uuid4()
    ws_uuid = uuid.uuid4()
    auto_no_ws_uuid = uuid.uuid4()

    db_rows: dict[str, dict[str, Any]] = {
        str(auto_uuid): {
            "automation_id": auto_uuid,
            "user_id": user_uuid,
            "workspace_id": ws_uuid,
            "name": "Bound Workspace Job",
            "status": "active",
            "config_version": 2,
            "active_version": 2,
            "instruction": 'Call researchdata.finance(route="estimates", ticker="NVDA")',
            "additional_context": {"note": 'Use researchdata.community(route="x-timeline", operation="tweets", handle="alice", limit=5)'},
            "audit_history": [],
            "deleted_at": None,
        },
        str(auto_no_ws_uuid): {
            "automation_id": auto_no_ws_uuid,
            "user_id": user_uuid,
            "workspace_id": None,
            "name": "Unbound Job",
            "status": "active",
            "config_version": 1,
            "active_version": 1,
            "instruction": 'Call researchdata.macro(route="market-regime", operation="snapshot")',
            "additional_context": None,
            "audit_history": [],
            "deleted_at": None,
        },
    }

    class _FakeCursor:
        def __init__(self, store: dict[str, dict[str, Any]]) -> None:
            self._store = store
            self._results: list[dict[str, Any]] = []
            self.rowcount = 0

        async def __aenter__(self) -> _FakeCursor:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            norm = " ".join(sql.split()).upper()
            self.rowcount = 0
            if norm.startswith("SET TRANSACTION"):
                self._results = []
            elif norm.startswith("SELECT AUTOMATION_ID, USER_ID"):
                self._results = [dict(r) for r in self._store.values() if r["deleted_at"] is None]
            elif norm.startswith("SELECT * FROM AUTOMATIONS") or norm.startswith("SELECT AUTOMATION_ID, CONFIG_VERSION"):
                aid = str(params[0])
                row = self._store.get(aid)
                self._results = [dict(row)] if row and row["deleted_at"] is None else []
            elif norm.startswith("UPDATE AUTOMATIONS"):
                inst, ctx_json, cv, av, upd_by, hist_json, aid, _uid = params
                row = self._store[str(aid)]
                row["instruction"] = inst
                row["additional_context"] = ctx_json.obj if hasattr(ctx_json, "obj") else ctx_json
                row["config_version"] = cv
                row["active_version"] = av
                row["updated_by"] = upd_by
                row["audit_history"] = hist_json.obj if hasattr(hist_json, "obj") else hist_json
                self.rowcount = 1

        async def fetchall(self) -> list[dict[str, Any]]:
            return list(self._results)

        async def fetchone(self) -> dict[str, Any] | None:
            return self._results[0] if self._results else None

    class _FakeConn:
        def __init__(self, store: dict[str, dict[str, Any]]) -> None:
            self._store = store
            self._staged: dict[str, dict[str, Any]] | None = None

        @asynccontextmanager
        async def transaction(self):
            snapshot = copy.deepcopy(self._store)
            try:
                yield
            except Exception:
                self._store.clear()
                self._store.update(snapshot)
                raise

        def cursor(self, **_kw: Any) -> _FakeCursor:
            return _FakeCursor(self._store)

    pool_events: list[str] = []

    class _FakePool:
        async def open(self) -> None:
            pool_events.append("open")

        async def close(self) -> None:
            pool_events.append("close")

    def _sync_pool_factory() -> _FakePool:
        pool_events.append("factory")
        return _FakePool()

    @asynccontextmanager
    async def _fake_get_db_conn(conn: Any = None):
        yield conn if conn is not None else _FakeConn(db_rows)

    async def _fake_lock_prefs(_uid: str, **_kw: Any) -> dict[str, Any]:
        return {}

    async def _fake_prep_hist(locked: dict[str, Any], _upd: dict[str, Any], **kw: Any):
        cv = int(locked.get("config_version") or 1) + 1
        hist = list(locked.get("audit_history") or [])
        hist.append({"action": kw["action"], "config_version": cv})
        return {
            "config_version": cv,
            "active_version": cv,
            "updated_by": kw["actor_user_id"],
            "audit_history": hist,
        }, False

    monkeypatch.setattr(mig, "get_or_create_pool", _sync_pool_factory)
    monkeypatch.setattr(mig, "get_db_connection", _fake_get_db_conn)
    monkeypatch.setattr(mig, "lock_and_fetch_user_preferences_for_snapshot", _fake_lock_prefs)
    monkeypatch.setattr(mig, "prepare_update_history_columns", _fake_prep_hist)

    plan_path = tmp_path / "plan.json"
    archive_dir = tmp_path / "archives"
    report_dir = tmp_path / "reports"

    # 1. --plan CLI (read-only: lists flagged rows with decision="pending")
    rc = await mig._async_main(["--plan", "--out", str(plan_path)])
    assert rc == 0
    assert pool_events == ["factory", "open", "close"]
    plan_data = json.loads(plan_path.read_text(encoding="utf-8"))
    by_id = {r["automation_id"]: r for r in plan_data["rows"]}
    assert by_id[str(auto_uuid)]["workspace_id"] == str(ws_uuid)
    assert by_id[str(auto_no_ws_uuid)]["workspace_id"] is None
    assert all(r["decision"] == "pending" for r in plan_data["rows"])
    assert "count=5" in by_id[str(auto_uuid)]["target_additional_context"]["note"]

    # Operator confirms both rows in plan file before --apply
    for row in plan_data["rows"]:
        row["decision"] = "apply"
    plan_path.write_text(json.dumps(plan_data, indent=2, ensure_ascii=False), encoding="utf-8")

    # 2. --apply <plan.json> CLI + post-commit rerun
    rc2 = await mig._async_main(["--apply", str(plan_path), "--archive-dir", str(archive_dir)])
    assert rc2 == 0
    archive_path = archive_dir / f"automation-instructions-b4-archive-{plan_data['plan_id']}.json"
    arch_data = json.loads(archive_path.read_text(encoding="utf-8"))
    assert arch_data.get("archive_sha256")
    assert {r["automation_id"]: r["workspace_id"] for r in arch_data["rows"]} == {
        str(auto_uuid): str(ws_uuid),
        str(auto_no_ws_uuid): None,
    }
    # Post-commit idempotent rerun (also verifying `--apply --plan <file>` form)
    rc2_rerun = await mig._async_main(["--apply", "--plan", str(plan_path), "--archive-dir", str(archive_dir)])
    assert rc2_rerun == 0

    # 3. Verify rollback report failure BEFORE commit rolls back DB transaction
    orig_dumps = mig.json.dumps

    def _boom_on_report(obj: Any, *a: Any, **kw: Any) -> str:
        if isinstance(obj, dict) and "rolled_back_at" in obj:
            raise TypeError("simulated report serialization error")
        return orig_dumps(obj, *a, **kw)

    monkeypatch.setattr(mig.json, "dumps", _boom_on_report)
    with pytest.raises(TypeError, match="simulated report serialization error"):
        await mig.rollback_migration_archive(arch_data, report_dir=report_dir)
    # DB rows MUST remain at migrated state (transaction rolled back!)
    assert "dalton_estimates.consensus" in db_rows[str(auto_uuid)]["instruction"]
    monkeypatch.setattr(mig.json, "dumps", orig_dumps)

    # 4. --rollback CLI + post-commit rerun
    rc3 = await mig._async_main(["--rollback", "--archive", str(archive_path), "--report-dir", str(report_dir)])
    assert rc3 == 0
    report_path = report_dir / f"rollback-report-{plan_data['plan_id']}.json"
    rep = json.loads(report_path.read_text(encoding="utf-8"))
    assert rep["restored_count"] == 2
    assert {r["automation_id"]: r["workspace_id"] for r in rep["restored_rows"]} == {
        str(auto_uuid): str(ws_uuid),
        str(auto_no_ws_uuid): None,
    }
    rc3_rerun = await mig._async_main(["--rollback", "--archive", str(archive_path), "--report-dir", str(report_dir)])
    assert rc3_rerun == 0
    rep2 = json.loads(report_path.read_text(encoding="utf-8"))
    assert rep2["skipped_already_restored_count"] == 2


@pytest.mark.asyncio
async def test_r2_item5_migrate_automation_archive_integrity_validation_before_db_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Item 5: Both `--apply` archive reuse and `--rollback` reject incomplete or corrupted
    archives BEFORE touching the database, while retaining digest-only rollback ignoring config_version."""
    mig = _load_module(
        "_r2_mig_item5",
        REPO_ROOT / "scripts/dalton/ops/prod/migrate_automation_instructions_b4.py",
    )

    rows = [
        {
            "automation_id": "a-1",
            "user_id": "u-1",
            "workspace_id": "ws-1",
            "name": "Job 1",
            "status": "active",
            "config_version": 1,
            "active_version": 1,
            "instruction": 'researchdata.finance(route="estimates", ticker="NVDA")',
            "additional_context": None,
            "deleted_at": None,
        },
        {
            "automation_id": "a-2",
            "user_id": "u-1",
            "workspace_id": "ws-1",
            "name": "Job 2",
            "status": "active",
            "config_version": 1,
            "active_version": 1,
            "instruction": 'researchdata.macro(route="market-regime", operation="snapshot")',
            "additional_context": None,
            "deleted_at": None,
        },
    ]
    plan = mig.plan_migration_from_rows(rows, plan_id="p-int-1")
    for r in plan["rows"]:
        r["decision"] = "apply"
    plan_sha = mig.compute_plan_sha256(plan)

    def _to_arch_row(plan_row: dict[str, Any]) -> dict[str, Any]:
        return {
            "plan_id": plan["plan_id"],
            "automation_id": plan_row["automation_id"],
            "user_id": plan_row["user_id"],
            "workspace_id": plan_row["workspace_id"],
            "name": plan_row["name"],
            "original_instruction": plan_row["original_instruction"],
            "original_instruction_sha256": plan_row["original_instruction_sha256"],
            "original_additional_context": copy.deepcopy(plan_row["original_additional_context"]),
            "original_additional_context_sha256": plan_row["original_additional_context_sha256"],
            "target_instruction": plan_row["target_instruction"],
            "target_instruction_sha256": mig.instruction_sha256(plan_row["target_instruction"]),
            "target_additional_context": copy.deepcopy(plan_row["target_additional_context"]),
            "target_additional_context_sha256": mig.additional_context_sha256(
                plan_row["target_additional_context"]
            ),
        }

    arch_row_0 = _to_arch_row(plan["rows"][0])
    arch_row_1 = _to_arch_row(plan["rows"][1])

    db_touched = False

    def _forbid_db(*_a: Any, **_kw: Any):
        nonlocal db_touched
        db_touched = True
        raise AssertionError("DB must NOT be touched when archive integrity validation fails!")

    monkeypatch.setattr(mig, "get_db_connection", _forbid_db)

    # 1. Incomplete reused archive (missing row a-2) -> rejected before DB open!
    incomplete_arch = {
        "schema_version": 1,
        "plan_id": plan["plan_id"],
        "plan_sha256": plan_sha,
        "rows": [copy.deepcopy(arch_row_0)],
    }
    arch_dir = tmp_path / "arch"
    arch_dir.mkdir()
    arch_file = arch_dir / f"automation-instructions-b4-archive-{plan['plan_id']}.json"
    arch_file.write_text(json.dumps(incomplete_arch), encoding="utf-8")

    with pytest.raises(RuntimeError, match="record set does not match plan rows"):
        await mig.apply_migration_plan(plan, archive_dir=arch_dir)
    assert not db_touched

    # 2. Archive missing archive_sha256 without expected_plan -> rejected before DB open!
    missing_sha_truncated_arch = {
        "schema_version": 1,
        "plan_id": plan["plan_id"],
        "plan_sha256": plan_sha,
        "rows": [copy.deepcopy(arch_row_0)],
    }
    with pytest.raises(ValueError, match="missing archive_sha256"):
        await mig.rollback_migration_archive(missing_sha_truncated_arch, report_dir=tmp_path)
    assert not db_touched

    # 2b. Legacy archive missing archive_sha256 WITH approved plan -> truncated record set still rejected!
    with pytest.raises(RuntimeError, match="record set does not match plan rows"):
        await mig.rollback_migration_archive(
            missing_sha_truncated_arch, expected_plan=plan, report_dir=tmp_path
        )
    assert not db_touched

    # 2c. Tampered original_instruction in archive (even with recomputed archive_sha256) -> rejected before DB open!
    tampered_row = copy.deepcopy(arch_row_0)
    tampered_row["original_instruction"] = "CORRUPTED CONTENT"
    tampered_arch = {
        "schema_version": 1,
        "plan_id": plan["plan_id"],
        "plan_sha256": plan_sha,
        "rows": [tampered_row, copy.deepcopy(arch_row_1)],
    }
    tampered_arch["archive_sha256"] = mig.compute_archive_sha256(tampered_arch)
    with pytest.raises(ValueError, match="original_instruction digest mismatch"):
        await mig.rollback_migration_archive(tampered_arch, report_dir=tmp_path)
    assert not db_touched

    # 3. Tampered archive_sha256 -> rejected on rollback before DB open!
    valid_arch = {
        "schema_version": 1,
        "plan_id": plan["plan_id"],
        "plan_sha256": plan_sha,
        "rows": [copy.deepcopy(arch_row_0), copy.deepcopy(arch_row_1)],
        "archive_sha256": "0" * 64,
    }
    with pytest.raises(ValueError, match="Archive integrity digest mismatch"):
        await mig.rollback_migration_archive(valid_arch, report_dir=tmp_path)
    assert not db_touched


@pytest.mark.asyncio
async def test_r2_item6_alphaengine_host_workspace_bucket_rate_limit_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Item 6: AlphaEngine on `:8951` rate-limits by verified workspace identity (`ws:<workspace>`)
    matching legacy bridge rules, so two workspaces of the same user do not contend while
    same-workspace requests contend and honor per-request timeout."""
    from src.dalton.research_host.app import ResearchHostConfig, ResearchHostRuntime, create_app
    from src.dalton.sandbox_caller_identity import sign_caller_token

    _set_state_env(monkeypatch, "b4_forwarding")

    ae_mod = _load_module(
        "_r2_ae_item6",
        REPO_ROOT / "scripts/dalton/research_runtime/host_connectors/alphaengine.py",
    )
    ae = ae_mod.AlphaEngineConnector(
        cache_db=tmp_path / "ae_cache.sqlite3",
        usage_file=tmp_path / "bridge-usage.json",
        alphaengine_usage_file=tmp_path / "usage.jsonl",
        query_log_dir=tmp_path / "queries",
        ownership_file=tmp_path / "ownership.json",
        max_inflight=4,
        max_inflight_per_caller=1,
        automation_reserved=1,
    )
    ae._owner_lock.acquire()
    ae._standby = False
    ae._recovery_failed = False

    ws_a_started = asyncio.Event()
    ws_b_started = asyncio.Event()
    release_all = asyncio.Event()
    observed_buckets: list[str] = []

    async def _slow_upstream(op: str, params: dict[str, Any], *, timeout_s: float) -> dict[str, Any]:
        _ = (op, timeout_s)
        q = str(params.get("doc_id") or "")
        observed_buckets.append(q)
        if q == "doc-ws-a-1":
            ws_a_started.set()
            await release_all.wait()
        elif q == "doc-ws-b-1":
            ws_b_started.set()
            await release_all.wait()
        return {
            "ok": True,
            "status": "ok",
            "data": {"structuredContent": {"text": "ok", "returned_chars": 2, "metadata": {"doc_id": q}}},
        }

    monkeypatch.setattr(ae, "_call_upstream_mcp", _slow_upstream)

    admin_secret = "item6-admin-secret"
    mcp_token = "item6-mcp-token"
    cfg = ResearchHostConfig(
        data_root=tmp_path / "host_root",
        mcp_token=mcp_token,
        admin_token=admin_secret,
    )
    rt = ResearchHostRuntime(cfg, capabilities_provider=effective_capabilities)
    rt.registry.register_connector(ae)  # type: ignore[arg-type]
    app = create_app(cfg, runtime=rt)

    tok_ws_a = sign_caller_token({"user": "user-same", "workspace": "ws-alpha", "thread": "t1"}, admin_token=admin_secret)
    tok_ws_b = sign_caller_token({"user": "user-same", "workspace": "ws-beta", "thread": "t2"}, admin_token=admin_secret)
    assert tok_ws_a and tok_ws_b

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8951") as client:
            def _post(doc_id: str, caller_tok: str, timeout_ms: int = 5000):
                return client.post(
                    "/mcp/alphaengine",
                    headers={
                        "Authorization": f"Bearer {mcp_token}",
                        "X-Dalton-Caller-Scope": "per-request",
                        "X-Dalton-Caller-Token": caller_tok,
                        "X-Dalton-Request-Timeout-Ms": str(timeout_ms),
                    },
                    json={
                        "jsonrpc": "2.0",
                        "id": doc_id,
                        "method": "tools/call",
                        "params": {"name": "get_document_info", "arguments": {"doc_id": doc_id}},
                    },
                )

            # Start ws-alpha and ws-beta concurrently (same user, DIFFERENT workspaces -> MUST both enter upstream!)
            t_a1 = asyncio.create_task(_post("doc-ws-a-1", tok_ws_a))
            await asyncio.wait_for(ws_a_started.wait(), timeout=2.0)

            t_b1 = asyncio.create_task(_post("doc-ws-b-1", tok_ws_b))
            await asyncio.wait_for(ws_b_started.wait(), timeout=2.0)
            assert "doc-ws-a-1" in observed_buckets and "doc-ws-b-1" in observed_buckets

            # A second concurrent call from ws-alpha (SAME workspace, per_caller=1) with short timeout MUST time out!
            r_a2 = await _post("doc-ws-a-2", tok_ws_a, timeout_ms=150)
            assert r_a2.status_code == 200
            sc_a2 = r_a2.json()["result"]["structuredContent"]
            assert sc_a2["ok"] is False and sc_a2["error_code"] in ("timeout", "upstream_timeout")

            release_all.set()
            r_a1, r_b1 = await asyncio.gather(t_a1, t_b1)
            assert r_a1.json()["result"]["structuredContent"]["ok"] is True
            assert r_b1.json()["result"]["structuredContent"]["ok"] is True
    finally:
        release_all.set()
        ae._owner_lock.release()


def test_r2_item8_export_ops_status_legacy_zero_seeded_bucket_upgrade() -> None:
    """Item 8: Upgrading from a Step-1 persisted state file with legacy zero-seeded placeholder
    buckets (`baseline_established=True`, no `seeded_only`) establishes a baseline on first real
    historical bucket read instead of backfilling historical totals."""
    ops = _load_module(
        "_r2_ops_item8",
        REPO_ROOT / "scripts/dalton/ops/prod/export_ops_status.py",
    )

    # Exact Step-1 pre-upgrade state shape (NO `seeded_only` field!)
    legacy_state: dict[str, Any] = {
        "schema_version": 1,
        "t_metrics_live": "2026-11-28T00:00:00+00:00",
        "boot_id": "boot-1",
        "samples": 5,
        "last_sample_at": "2026-11-28T01:00:00+00:00",
        "research_host": {"connectors": {}, "ingests": {}, "guidepoint": {}},
        "legacy_bridge": {"forwarded_calls_by_route": {}, "forwarded_ingests_by_target": {}},
        "public_stdio_sources": {
            "sec": {
                "baseline_established": True,
                "last_boot_id": None,
                "boot_changes": 0,
                "last_raw": {"requests": 0, "ok": 0, "failures": 0, "timeouts": 0},
                "last_workers": {},
                "accumulated": {"requests": 0, "ok": 0, "failures": 0, "timeouts": 0},
                "last_ok_at": None,
                "last_status": None,
                "last_error_code": None,
                "last_sample_at": None,
            }
        },
        "public_stdio_probes": {},
    }

    # First read after upgrade sees a historical bucket lacking `first_sample_at` with 42 historical calls
    s1 = ops.update_short_observation_state(
        legacy_state,
        research_host_status=200,
        research_host_health={"ok": True, "draining": False, "boot_id": "rh-1"},
        legacy_bridge_status=200,
        legacy_bridge_health={"ok": True, "draining": False, "boot_id": "br-1"},
        public_stdio_metrics={
            "sec": {
                "series_id": "sec-series-legacy",
                "requests": 42,
                "ok": 40,
                "failures": 2,
                "timeouts": 0,
                "last_sample_at": "2026-11-28T01:05:00+00:00",
            }
        },
        now=datetime(2026, 11, 28, 1, 5, tzinfo=UTC),
    )
    sec_entry = s1["public_stdio_sources"]["sec"]
    assert sec_entry["accumulated"]["requests"] == 0, (
        f"Historical count must NOT be backfilled from legacy zero-seeded bucket: {sec_entry}"
    )
    assert sec_entry["last_raw"]["requests"] == 42
    assert sec_entry["seeded_only"] is False

    # Second read sees 3 new live calls -> accumulated delta == 3
    s2 = ops.update_short_observation_state(
        s1,
        research_host_status=200,
        research_host_health={"ok": True, "draining": False, "boot_id": "rh-1"},
        legacy_bridge_status=200,
        legacy_bridge_health={"ok": True, "draining": False, "boot_id": "br-1"},
        public_stdio_metrics={
            "sec": {
                "series_id": "sec-series-legacy",
                "requests": 45,
                "ok": 43,
                "failures": 2,
                "timeouts": 0,
                "last_sample_at": "2026-11-28T01:10:00+00:00",
            }
        },
        now=datetime(2026, 11, 28, 1, 10, tzinfo=UTC),
    )
    assert s2["public_stdio_sources"]["sec"]["accumulated"]["requests"] == 3


def test_r2_item9_daily_filing_alert_core_capability_gate_and_package_export(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Item 9: `dalton-daily-filing-alert/SKILL.md` gates `dalton_cnhk` behind `DALTON_CAP:cn_hk`,
    provides a public CNINFO/HKEXnews path in Core, and stays clean in both runtime assembly and
    `package_release.sh` Core export."""
    import subprocess

    skill_path = REPO_ROOT / "plugins/dalton/skills/dalton-daily-filing-alert/SKILL.md"
    raw = skill_path.read_text(encoding="utf-8")

    # 1. Standalone Core runtime assembly
    _set_state_env(monkeypatch, "core_split_public")
    core_caps = effective_capabilities()
    core_rendered = ca_mod.assemble_text(raw, path=skill_path, capabilities=core_caps)
    assert "dalton_cnhk" not in core_rendered
    assert "researchdata" not in core_rendered
    assert "DALTON_CAP" not in core_rendered
    assert "cninfo.com.cn" in core_rendered and "hkexnews.hk" in core_rendered

    # 2. Everflow b3b_steady & rollback -> verbatim main `from tools.researchdata import finance`
    for st in ("b3b_steady", "rollback_to_b3b"):
        _set_state_env(monkeypatch, st)
        ev_caps = effective_capabilities()
        ev_rendered = ca_mod.assemble_text(raw, path=skill_path, capabilities=ev_caps)
        assert "from tools.researchdata import finance" in ev_rendered
        assert "dalton_cnhk" not in ev_rendered

    # 3. Everflow b4_forwarding / b4_discord_only -> `from tools import dalton_cnhk`
    for st in ("b4_forwarding", "b4_discord_only"):
        _set_state_env(monkeypatch, st)
        ev_caps = effective_capabilities()
        b4_rendered = ca_mod.assemble_text(raw, path=skill_path, capabilities=ev_caps)
        assert "from tools import dalton_cnhk" in b4_rendered
        assert "dalton_cnhk.filings(" in b4_rendered
        assert "tools.researchdata" not in b4_rendered

    # 4. Verify package_release.sh's embedded Everflow-block stripper cleans the exported file
    pkg_sh = (REPO_ROOT / "scripts/standalone/package_release.sh").read_text(encoding="utf-8")
    m = re.search(r'python3 - "\$\{EXPORT_ROOT\}/plugins" <<\'PY\'\n(.*?)\nPY', pkg_sh, re.DOTALL)
    assert m is not None, "package_release.sh plugin stripper snippet not found"
    fake_plugins = tmp_path / "plugins" / "dalton" / "skills" / "dalton-daily-filing-alert"
    fake_plugins.mkdir(parents=True)
    exported_md = fake_plugins / "SKILL.md"
    exported_md.write_text(raw, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-c", m.group(1), str(tmp_path / "plugins")],
        check=True,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0
    exported_text = exported_md.read_text(encoding="utf-8")
    assert "dalton_cnhk" not in exported_text
    assert "researchdata" not in exported_text
    assert "DALTON_CAP" not in exported_text
    assert "cninfo.com.cn" in exported_text and "hkexnews.hk" in exported_text


@pytest.mark.asyncio
async def test_r2_item10_gws_migration_probe_and_office_get_event_cutover_states(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Item 10: OfficeConnector `/internal/tracker-calendar/legacy-gws` supports `get_event`,
    and `gws_migration_probe.py` resolves URL & admin token uniformly by cutover state across
    `runtime-info`, `get_event`, and `health_check` (never letting env `DALTON_BRIDGE_URL` override B4)."""
    office_mod = _load_module(
        "_r2_office_item10",
        REPO_ROOT / "scripts/dalton/research_runtime/host_connectors/office.py",
    )
    probe_mod = _load_module(
        "_r2_gws_probe_item10",
        REPO_ROOT / "scripts/dalton/ops/gws_migration_probe.py",
    )

    # 1. OfficeConnector admin callback handles `get_event` (returns 200, not 400!)
    async def _fake_gws_exec(argv: list[str], _deadline: float) -> tuple[int, bytes, bytes]:
        if argv[1:4] == ["calendar", "events", "get"]:
            return (
                0,
                json.dumps(
                    {
                        "id": "evt_12345",
                        "summary": "NVDA (NVDA) Earnings — Q3 [AMC]",
                        "description": "Tracker event\n[dalton-tracker]",
                        "start": {"dateTime": "2026-11-29T16:00:00-05:00", "timeZone": "America/New_York"},
                        "end": {"dateTime": "2026-11-29T16:30:00-05:00", "timeZone": "America/New_York"},
                    }
                ).encode("utf-8"),
                b"",
            )
        return 0, json.dumps({"items": []}).encode("utf-8"), b""

    office = office_mod.OfficeConnector(
        data_root=tmp_path / "office_home",
        environ={"DALTON_GCAL_CALENDAR_ID": "cal-prod-123"},
        gws_runner=_fake_gws_exec,
    )
    code_get, body_get = await office.handle_tracker_calendar_legacy_gws(
        {"operation": "get_event", "arguments": {"event_id": "evt_12345"}}
    )
    assert code_get == 200, f"Expected 200 for get_event, got {code_get}: {body_get}"
    assert body_get["payload"]["ok"] is True
    assert body_get["payload"]["data"]["id"] == "evt_12345"

    # Public MCP gcal tool still rejects admin-only get_event cleanly
    pub_res = await office.call_tool(
        "gcal",
        {"operation": "get_event", "event_id": "evt_12345"},
        active_caps=frozenset({CapabilityId.FUND_AUTOMATIONS}),
    )
    assert pub_res["ok"] is False and pub_res["error_code"] == "invalid_arguments"

    # 2. Probe CLI does NOT treat env DALTON_BRIDGE_URL as an explicit `--bridge-url` override
    monkeypatch.setenv("DALTON_BRIDGE_URL", "http://127.0.0.1:8960")
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "legacy-admin-secret")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "host-admin-secret")

    parsed_default = probe_mod.build_parser().parse_args(["prod-readonly-check"])
    assert parsed_default.bridge_url == ""
    parsed_explicit = probe_mod.build_parser().parse_args(
        ["prod-readonly-check", "--bridge-url", "http://127.0.0.1:9999"]
    )
    assert parsed_explicit.bridge_url == "http://127.0.0.1:9999"
    parsed_write_default = probe_mod.build_parser().parse_args(["prod-write-roundtrip"])
    assert parsed_write_default.bridge_url == ""
    parsed_write_explicit = probe_mod.build_parser().parse_args(
        ["prod-write-roundtrip", "--bridge-url", "http://127.0.0.1:9999"]
    )
    assert parsed_write_explicit.bridge_url == "http://127.0.0.1:9999"

    # 3. Verify Stage B1 (`run_prod_readonly_check --check-legacy-health`) and Stage B2
    #    (`run_prod_write_roundtrip`) across ALL 3 cutover states using REAL `OfficeConnector`
    #    (:8951) and REAL `ResearchDataBridge` (:8960), both implementing admin `get_event`.
    from contextlib import asynccontextmanager
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    from src.dalton.database import user_integrations as integrations_db
    from src.dalton.database.user_integrations import IntegrationStatus
    from src.dalton.integrations import tracker_calendar as tc_mod
    from src.dalton.integrations.constants import (
        GOOGLE_SCOPE_CALENDAR_EVENTS,
        GOOGLE_SCOPE_CALENDAR_LIST_RO,
    )
    from src.dalton.integrations.google_calendar import (
        GoogleCalendarAPIError,
        GoogleCalendarMCPClient,
    )
    from src.dalton.services.user_integrations_oauth import FreshAccessToken

    bridge_mod = _load_module(
        "_r3_bridge_item10",
        REPO_ROOT / "scripts/dalton/researchdata_bridge.py",
    )

    monkeypatch.setenv("DALTON_GCAL_CALENDAR_ID", "cal-prod-123")
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", "owner-probe-1")
    gws_fake_bin = tmp_path / "fake_gws"
    gws_fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    gws_fake_bin.chmod(0o755)
    created_probe_events: dict[str, dict[str, Any]] = {}
    event_seq = 0

    async def _real_gws_exec(argv: list[str], _arg2: Any) -> tuple[int, bytes, bytes]:
        if argv[1:3] == ["auth", "status"]:
            return 0, json.dumps({"email": "ops@example.com"}).encode("utf-8"), b""
        if argv[1:4] == ["calendar", "events", "get"]:
            p_idx = argv.index("--params") + 1
            ev_id = json.loads(argv[p_idx]).get("eventId", "")
            ev = created_probe_events.get(ev_id)
            if ev is None:
                return 1, b"", b"404 notFound"
            return 0, json.dumps(ev).encode("utf-8"), b""
        if argv[1:4] == ["calendar", "events", "list"]:
            return 0, json.dumps({"items": []}).encode("utf-8"), b""
        return 0, json.dumps({"items": []}).encode("utf-8"), b""

    office_real = office_mod.OfficeConnector(
        data_root=tmp_path / "office_home_real",
        gws_bin=gws_fake_bin,
        environ={"DALTON_GCAL_CALENDAR_ID": "cal-prod-123"},
        gws_runner=_real_gws_exec,
    )

    bridge_cfg = bridge_mod.BridgeConfig.__new__(bridge_mod.BridgeConfig)
    bridge_cfg.gws_bin = gws_fake_bin
    bridge_cfg.research_home = tmp_path / "bridge_home_real"
    bridge_cfg.research_home.mkdir(parents=True, exist_ok=True)
    bridge_real = bridge_mod.ResearchDataBridge.__new__(bridge_mod.ResearchDataBridge)
    bridge_real.cfg = bridge_cfg
    monkeypatch.setattr(
        bridge_real,
        "_exec_gws",
        create_autospec(bridge_real._exec_gws, side_effect=_real_gws_exec),
    )

    rw_row = SimpleNamespace(
        owner_id="owner-probe-1",
        oauth_client_id="client-1",
        provider="google",
        service="calendar",
        status=IntegrationStatus.CONNECTED,
        auth_epoch=1,
        provider_email="ops@example.com",
        provider_account_id="sub-ops-1",
        granted_scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        preferences={
            "tracker_calendar_id": "cal-prod-123",
            "tracker_calendar_write_authorized": True,
        },
    )

    @asynccontextmanager
    async def _noop_pool() -> Any:
        yield None

    monkeypatch.setattr(probe_mod, "open_probe_db_pool", _noop_pool)
    monkeypatch.setattr(
        integrations_db,
        "get_connection",
        create_autospec(integrations_db.get_connection, return_value=rw_row),
    )
    monkeypatch.setattr(
        tc_mod,
        "ensure_fresh_access_token",
        create_autospec(
            tc_mod.ensure_fresh_access_token,
            return_value=FreshAccessToken(
                access_token="stub-access-tok",
                provider="google",
                service="calendar",
                oauth_client_id="client-1",
                provider_account_id="sub-ops-1",
                auth_epoch=1,
                token_generation=1,
                granted_scopes=rw_row.granted_scopes,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            ),
        ),
    )

    def _make_fake_mcp_handler(state_label: str) -> Any:
        async def _fake_mcp_call(
            *,
            access_token: str,
            tool_name: str,
            arguments: dict[str, Any],
        ) -> dict[str, Any]:
            nonlocal event_seq
            _ = access_token
            if tool_name == "list_events":
                q = str(arguments.get("query") or arguments.get("q") or "").strip()
                items = list(created_probe_events.values())
                if q:
                    items = [
                        ev
                        for ev in items
                        if q in str(ev.get("summary") or "") or q in str(ev.get("description") or "")
                    ]
                return {"events": items}
            if tool_name == "create_event":
                event_seq += 1
                ev = {
                    "id": f"evt_{state_label}_{event_seq}",
                    "summary": arguments.get("summary", ""),
                    "description": arguments.get("description", ""),
                    "start": {
                        "dateTime": f"{arguments.get('startTime', '2026-12-01T08:00:00')}-05:00",
                        "timeZone": arguments.get("timeZone", "America/New_York"),
                    },
                    "end": {
                        "dateTime": f"{arguments.get('endTime', '2026-12-01T08:30:00')}-05:00",
                        "timeZone": arguments.get("timeZone", "America/New_York"),
                    },
                }
                created_probe_events[ev["id"]] = ev
                return ev
            if tool_name == "get_event":
                ev_id = str(arguments.get("eventId") or "")
                ev = created_probe_events.get(ev_id)
                if ev is None:
                    raise GoogleCalendarAPIError("notFound", status_code=404, error_code="404")
                return ev
            if tool_name == "delete_event":
                created_probe_events.pop(str(arguments.get("eventId") or ""), None)
                return {"deleted": True}
            return {}

        return _fake_mcp_call

    for state_name, exp_base, exp_tok, exp_host_hdr in (
        ("b4_forwarding", "http://127.0.0.1:8951", "host-admin-secret", True),
        ("b4_discord_only", "http://127.0.0.1:8951", "host-admin-secret", True),
        ("rollback_to_b3b", "http://127.0.0.1:8960", "legacy-admin-secret", False),
    ):
        _set_state_env(monkeypatch, state_name)
        monkeypatch.setenv("DALTON_BRIDGE_URL", "http://127.0.0.1:8960")
        monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "legacy-admin-secret")
        monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
        monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "host-admin-secret")
        created_probe_events.clear()
        seen_calls: list[tuple[str, str, dict[str, str], str | None]] = []

        mcp_client = create_autospec(GoogleCalendarMCPClient, instance=True)
        mcp_client.call_mcp_tool.side_effect = _make_fake_mcp_handler(state_name)
        mock_client = create_autospec(httpx.AsyncClient, instance=True)

        async def _real_get(url: str, *, headers: dict[str, str], **_kw: Any) -> httpx.Response:
            seen_calls.append(("GET", url, dict(headers), None))
            if url.startswith("http://127.0.0.1:8951"):
                c, p = await office_real.handle_tracker_calendar_runtime_info()
            else:
                c, p = await bridge_real.handle_tracker_calendar_runtime_info()
            return httpx.Response(c, json=p)

        async def _real_post(
            url: str, *, json: dict[str, Any], headers: dict[str, str], **_kw: Any
        ) -> httpx.Response:
            op = str(json.get("operation") or "")
            seen_calls.append(("POST", url, dict(headers), op))
            if url.startswith("http://127.0.0.1:8951"):
                c, p = await office_real.handle_tracker_calendar_legacy_gws(json)
            else:
                c, p = await bridge_real.handle_tracker_calendar_legacy_gws(json)
            return httpx.Response(c, json=p)

        mock_client.get.side_effect = _real_get
        mock_client.post.side_effect = _real_post

        ro_code, ro_report = await probe_mod.run_prod_readonly_check(
            owner_id="owner-probe-1",
            expected_calendar_id="cal-prod-123",
            check_legacy_health=True,
            http_client=mock_client,
            google_client=mcp_client,
            now_et=datetime(2026, 11, 29, 9, 0, tzinfo=ZoneInfo("America/New_York")),
        )
        assert ro_code == 0 and ro_report["ok"] is True, f"{state_name} readonly failed: {ro_report}"
        assert ro_report["legacy_gws_health_check"]["ok"] is True
        assert not created_probe_events, "prod-readonly-check must stay strictly read-only"

        wr_code, wr_report = await probe_mod.run_prod_write_roundtrip(
            owner_id="owner-probe-1",
            expected_calendar_id="cal-prod-123",
            http_client=mock_client,
            google_client=mcp_client,
            now_et=datetime(2026, 11, 29, 9, 0, tzinfo=ZoneInfo("America/New_York")),
            uncertain_create_retry_delay_s=0.0,
        )
        assert wr_code == 0 and wr_report["ok"] is True, f"{state_name} write roundtrip failed: {wr_report}"
        rb_checks = [c for c in wr_report["checks"] if c["name"] == "cross_channel_bridge_gws_readback"]
        assert len(rb_checks) == 1 and rb_checks[0]["status"] == "passed"
        assert not created_probe_events, "Probe events must be cleaned up after roundtrip"

        post_ops = [op for m, _u, _h, op in seen_calls if m == "POST"]
        assert "health_check" in post_ops and "get_event" in post_ops
        for _method, url, hdrs, _op in seen_calls:
            assert url.startswith(exp_base), f"{state_name}: expected {exp_base}, got {url}"
            assert hdrs.get("Authorization") == f"Bearer {exp_tok}"
            assert hdrs.get("X-Dalton-Bridge-Token") == exp_tok
            if exp_host_hdr:
                assert hdrs.get("X-Dalton-Research-Admin-Token") == exp_tok
            else:
                assert "X-Dalton-Research-Admin-Token" not in hdrs

    # 3b. Cutover conflict fails closed across all three target-resolved helpers
    _set_state_env(monkeypatch, "cutover_mode_conflict")
    assert probe_mod.resolve_tracker_calendar_bridge_target() is None
    assert await probe_mod.fetch_bridge_tracker_runtime_info() is None
    assert await probe_mod.fetch_bridge_legacy_gws_event(event_id="evt_12345") is None
    assert await probe_mod.fetch_bridge_legacy_gws_health() is None

    # 4. Negative contract: if new research-host (:8951) returns 400 on get_event under b4_forwarding,
    #    probe MUST fail (no silent fallback on new host) while still deleting all created probe events.
    _set_state_env(monkeypatch, "b4_forwarding")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "host-admin-secret")
    created_probe_events.clear()
    neg_mcp = create_autospec(GoogleCalendarMCPClient, instance=True)
    neg_mcp.call_mcp_tool.side_effect = _make_fake_mcp_handler("neg")
    neg_http = create_autospec(httpx.AsyncClient, instance=True)

    async def _neg_get(url: str, *, headers: dict[str, str], **_kw: Any) -> httpx.Response:
        _ = url, headers
        c, p = await office_real.handle_tracker_calendar_runtime_info()
        return httpx.Response(c, json=p)

    async def _neg_post(url: str, *, json: dict[str, Any], headers: dict[str, str], **_kw: Any) -> httpx.Response:
        _ = url, headers
        if json.get("operation") == "get_event":
            return httpx.Response(400, json={"ok": False, "error": "Unsupported"})
        c, p = await office_real.handle_tracker_calendar_legacy_gws(json)
        return httpx.Response(c, json=p)

    neg_http.get.side_effect = _neg_get
    neg_http.post.side_effect = _neg_post
    neg_code, neg_report = await probe_mod.run_prod_write_roundtrip(
        owner_id="owner-probe-1",
        expected_calendar_id="cal-prod-123",
        http_client=neg_http,
        google_client=neg_mcp,
        now_et=datetime(2026, 11, 29, 9, 0, tzinfo=ZoneInfo("America/New_York")),
        uncertain_create_retry_delay_s=0.0,
    )
    assert neg_code == 1 and neg_report["ok"] is False
    neg_rb_checks = [c for c in neg_report["checks"] if c["name"] == "cross_channel_bridge_gws_readback"]
    assert len(neg_rb_checks) == 1 and neg_rb_checks[0]["status"] == "failed"
    assert not created_probe_events


def test_r3_core_profile_discord_history_does_not_enable_b4_and_package_export_strips_b4(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Codex R2 L5 (High): Core profile mounting `dalton_discord_history` MUST NOT activate
    `batch4_connectors` or surface unmounted Everflow connectors; `package_release.sh` MUST
    strip `batch4_connectors` from exported skills/YAML/workflows (e.g. ToB weekly)."""
    import subprocess
    from src.dalton.profile import DeploymentProfile

    # 1. Core profile with `dalton_discord_history` discovered -> zero Everflow B4 connectors in delivered skills
    _set_state_env(monkeypatch, "core_split_public")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "true")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "true")
    monkeypatch.setenv(
        "DALTON_DISCORD_HISTORY_MCP_URL", "https://channel-gateway.example.com/mcp/discord-history"
    )
    core_caps = effective_capabilities(profile=DeploymentProfile.CORE)
    disc_only = {"dalton_discord_history": {"enabled": True, "tools": ["research"]}}

    everflow_b4_tokens = (
        "dalton_alphaengine",
        "dalton_estimates",
        "dalton_cnhk",
        "dalton_office",
        "dalton_market_regime",
        "dalton_community",
        "dalton_discord_history",
    )
    from harness.agent.subagents.merge import plugin_definition
    from src.server.services.plugins.bundled import bundled_agent_plans
    from src.server.services.subagents.frontmatter import load_frontmatter

    # Bundled agent definitions parse YAML frontmatter first, then assemble description/body
    # and filter preferred_connectors via is_mcp_server_enabled_by_capability.
    ev_path = REPO_ROOT / "plugins/dalton/agents/dalton-evidence.md"
    ev_meta, ev_body = load_frontmatter(ev_path.read_text(encoding="utf-8"))
    ev_rendered_body = ca_mod.assemble_text(
        f"{ev_meta.get('description', '')}\n{ev_body}",
        path=ev_path,
        capabilities=core_caps,
        discovered_servers=disc_only,
    )
    ev_leaked = [tok for tok in everflow_b4_tokens if tok in ev_rendered_body]
    assert not ev_leaked, f"Core + discord_history leaked Everflow connector(s) in dalton-evidence body: {ev_leaked}"
    from src.server.services.plugins.bundled import _bundled_agent_plans

    _bundled_agent_plans.cache_clear()
    ev_plans = [plan for _b, plan in bundled_agent_plans() if plan.name == "dalton-evidence"]
    assert len(ev_plans) == 1
    ev_core_defn = plugin_definition(ev_plans[0].row, bundled=True)
    assert not (set(everflow_b4_tokens) & set(ev_core_defn.preferred_connectors)), (
        f"Core + discord_history leaked Everflow connector(s) in dalton-evidence preferred_connectors: "
        f"{ev_core_defn.preferred_connectors}"
    )

    for rel in (
        "plugins/dalton/skills/dalton-tob-industry-weekly/SKILL.md",
        "plugins/dalton/skills/dalton-daily-filing-alert/SKILL.md",
        "plugins/dalton/skills/dalton-humanoid-robot-weekly/SKILL.md",
        "plugins/dalton/skills/dalton-global-consumer-weekly/SKILL.md",
        "plugins/dalton/skills/dalton-china-consumer-weekly/SKILL.md",
    ):
        p = REPO_ROOT / rel
        rendered = ca_mod.assemble_text(
            p.read_text(encoding="utf-8"),
            path=p,
            capabilities=core_caps,
            discovered_servers=disc_only,
        )
        leaked = [tok for tok in everflow_b4_tokens if tok in rendered]
        assert not leaked, f"Core + discord_history leaked Everflow connector(s) in {rel}: {leaked}"

    # 2. Everflow B4 partial discovery (alphaengine mounted, cnhk NOT mounted) -> trims `cn_hk` per connector
    _set_state_env(monkeypatch, "b4_forwarding")
    ev_caps = effective_capabilities(profile=DeploymentProfile.EVERFLOW)
    dfa_path = REPO_ROOT / "plugins/dalton/skills/dalton-daily-filing-alert/SKILL.md"
    dfa_partial = ca_mod.assemble_text(
        dfa_path.read_text(encoding="utf-8"),
        path=dfa_path,
        capabilities=ev_caps,
        discovered_servers={"dalton_alphaengine": {"enabled": True, "tools": ["search_library"]}},
    )
    assert "dalton_cnhk" not in dfa_partial
    assert "cninfo.com.cn" in dfa_partial

    # 3. package_release.sh embedded stripper removes `batch4_connectors` across plugins & workflows
    pkg_sh = (REPO_ROOT / "scripts/standalone/package_release.sh").read_text(encoding="utf-8")
    m = re.search(r'python3 - "\$\{EXPORT_ROOT\}/plugins" <<\'PY\'\n(.*?)\nPY', pkg_sh, re.DOTALL)
    assert m is not None
    stage = tmp_path / "export_stage"
    for rel in (
        "plugins/dalton/skills/dalton-tob-industry-weekly/SKILL.md",
        "plugins/dalton/skills/dalton-tob-industry-weekly/references/source-universe.yaml",
        "plugins/dalton/skills/dalton-daily-filing-alert/SKILL.md",
        "workflows/topic-research/workflow.js",
    ):
        dst = stage / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text((REPO_ROOT / rel).read_text(encoding="utf-8"), encoding="utf-8")

    subprocess.run(
        [sys.executable, "-c", m.group(1), str(stage / "plugins")],
        check=True,
        capture_output=True,
        text=True,
    )
    for rel in (
        "plugins/dalton/skills/dalton-tob-industry-weekly/SKILL.md",
        "plugins/dalton/skills/dalton-tob-industry-weekly/references/source-universe.yaml",
        "plugins/dalton/skills/dalton-daily-filing-alert/SKILL.md",
        "workflows/topic-research/workflow.js",
    ):
        txt = (stage / rel).read_text(encoding="utf-8")
        assert "DALTON_CAP:batch4_connectors" not in txt, f"{rel} still has batch4_connectors marker"
        for tok in everflow_b4_tokens:
            assert tok not in txt, f"Core export {rel} still mentions {tok}"


def test_r3_weekly_plan_cutover_config_precedence_sec_independent_and_both_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Codex R2 L7 & Grok R2 L16/L19: Cutover state restricts allowable entries (rollback ignores
    stale B4 config), workspace config confirms specific server availability (missing server is NOT
    marked active by cutover state), SEC checks `dalton_sec` independently, and both-unavailable is handled."""
    import argparse
    import datetime as dt

    ct = _load_module(
        "_r3_ct",
        REPO_ROOT / "plugins/dalton/skills/dalton-conventions/scripts/connector_transport.py",
    )
    gcw = _load_module(
        "_r3_gcw",
        REPO_ROOT / "plugins/dalton/skills/dalton-global-consumer-weekly/scripts/global_consumer_weekly.py",
    )
    mw_scripts = str(REPO_ROOT / "plugins/dalton/skills/dalton-mark-weekly-newenergy/scripts")
    if mw_scripts not in sys.path:
        sys.path.insert(0, mw_scripts)
    mw = _load_module(
        "_r3_mw",
        REPO_ROOT / "plugins/dalton/skills/dalton-mark-weekly-newenergy/scripts/mark_weekly.py",
    )
    monkeypatch.setattr(
        gcw,
        "build_index",
        lambda _as_of: {
            "subsectors": [],
            "as_of_anchor": "2026-11-27",
            "requested_as_of": "2026-11-27",
            "price_as_of": "2026-11-27",
            "holiday_note": "",
            "missing_count": 0,
            "market_as_of": {},
        },
    )
    monkeypatch.setattr(gcw, "read_checkpoints", lambda: [])

    # 1. Rollback (b3b_steady) with STALE B4 config listing dalton_alphaengine & researchdata -> MUST NOT output B4!
    stale_b4_cfg = tmp_path / "stale_b4.json"
    stale_b4_cfg.write_text(
        json.dumps(
            {
                "servers": {
                    "dalton_alphaengine": {"enabled": True},
                    "dalton_community": {"enabled": True},
                    "dalton_sec": {"enabled": True},
                    "researchdata": {"enabled": True},
                }
            }
        ),
        encoding="utf-8",
    )
    _set_state_env(monkeypatch, "rollback_to_b3b")
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(stale_b4_cfg))
    assert ct.is_batch4_server_active("dalton_alphaengine") is False
    assert ct.resolve_batch4_plan_entry("dalton_alphaengine") == "legacy"
    mw_rb = mw.build_plan(dt.date(2026, 11, 27))
    assert mw_rb["alphaengine"][0]["call"]["route"] == "alphaengine"
    assert "server" not in mw_rb["alphaengine"][0]["call"]

    # 2. b4_discord_only with ONLY dalton_sec mounted (missing alphaengine & community) ->
    #    SEC emits dalton_sec.list_filings, while AlphaEngine & Community are unavailable (never B4, never legacy)!
    sec_only_cfg = tmp_path / "sec_only.json"
    sec_only_cfg.write_text(
        json.dumps({"servers": {"dalton_sec": {"enabled": True}}}),
        encoding="utf-8",
    )
    _set_state_env(monkeypatch, "b4_discord_only")
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(sec_only_cfg))
    assert ct.resolve_batch4_plan_entry("dalton_sec") == "dedicated"
    assert ct.resolve_batch4_plan_entry("dalton_alphaengine") == "unavailable"
    assert ct.is_batch4_server_active("dalton_alphaengine") is False

    gcw.cmd_plan(argparse.Namespace(as_of="2026-11-27", focus=3))
    gcw_out = json.loads(capsys.readouterr().out)
    next_joined = "\n".join(gcw_out["next"])
    assert "dalton_sec.list_filings(" in next_joined
    assert 'finance(route="sec"' not in next_joined
    assert "dalton_alphaengine.search_library(" not in next_joined
    assert 'research(route="alphaengine"' not in next_joined
    assert "跳过卖方库检索" in next_joined
    assert "跳过 last30days" in next_joined

    # 3. Both entries unavailable (empty servers config under b4_discord_only) -> SEC, AE, mark_weekly handle cleanly
    empty_cfg = tmp_path / "empty.json"
    empty_cfg.write_text(json.dumps({"servers": {}}), encoding="utf-8")
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(empty_cfg))
    assert ct.resolve_batch4_plan_entry("dalton_sec") == "unavailable"
    assert ct.resolve_batch4_plan_entry("dalton_alphaengine") == "unavailable"
    gcw.cmd_plan(argparse.Namespace(as_of="2026-11-27", focus=3))
    gcw_empty = "\n".join(json.loads(capsys.readouterr().out)["next"])
    assert "dalton_sec.list_filings(" not in gcw_empty
    assert 'finance(route="sec"' not in gcw_empty
    assert "改用公开 SEC EDGAR" in gcw_empty

    mw_unavail = mw.build_plan(dt.date(2026, 11, 27))
    assert mw_unavail["alphaengine"][0]["call"]["unavailable"] is True
    assert mw_unavail["get_document"]["unavailable"] is True
    res_unavail = mw._call_research(mw_unavail["alphaengine"][0]["call"])
    assert res_unavail["ok"] is False and res_unavail["error"] == "alphaengine_connector_unavailable"


def test_r3_daily_filing_alert_and_humanoid_robot_prose_cutover_and_core_clean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Grok R2 L15 & L17: Prose (intro, window, retry, failure, scope) switches alongside code blocks."""
    from src.dalton.profile import DeploymentProfile

    dfa_path = REPO_ROOT / "plugins/dalton/skills/dalton-daily-filing-alert/SKILL.md"
    hrw_path = REPO_ROOT / "plugins/dalton/skills/dalton-humanoid-robot-weekly/SKILL.md"
    dfa_raw = dfa_path.read_text(encoding="utf-8")
    hrw_raw = hrw_path.read_text(encoding="utf-8")

    # 1. Batch 4 (b4_forwarding & b4_discord_only): prose matches B4 connectors with zero `finance` / `community`
    for st in ("b4_forwarding", "b4_discord_only"):
        _set_state_env(monkeypatch, st)
        ev_caps = effective_capabilities(profile=DeploymentProfile.EVERFLOW)
        dfa_b4 = ca_mod.assemble_text(dfa_raw, path=dfa_path, capabilities=ev_caps)
        assert "`finance`" not in dfa_b4
        assert "`cn-hk`" not in dfa_b4
        assert "用同样的 `route`、`operation`" not in dfa_b4
        assert "用同样的 `ticker`、`limit` 再调用 `dalton_cnhk.filings`" in dfa_b4
        assert "A 股和港股列表来自 `dalton_cnhk.filings`" in dfa_b4
        assert "A 股与港股的 `dalton_cnhk.filings` 一次都没有写成 raw JSON" in dfa_b4

        hrw_b4 = ca_mod.assemble_text(hrw_raw, path=hrw_path, capabilities=ev_caps)
        assert "时间线用 `dalton_community.x_timeline`" in hrw_b4
        assert "时间线用 `community`" not in hrw_b4

    # 2. Core profile: daily-filing-alert has zero `finance` / `dalton_cnhk` / `cn-hk` even in failure & scope sections
    _set_state_env(monkeypatch, "core_split_public")
    core_caps = effective_capabilities(profile=DeploymentProfile.CORE)
    dfa_core = ca_mod.assemble_text(dfa_raw, path=dfa_path, capabilities=core_caps)
    assert "`finance`" not in dfa_core
    assert "dalton_cnhk" not in dfa_core
    assert "`cn-hk`" not in dfa_core
    assert "公开公告通道" in dfa_core
    assert "公开公告检索" in dfa_core

    # 3. b3b_steady & rollback: prose preserves original `finance` / `community` wording
    for st in ("b3b_steady", "rollback_to_b3b"):
        _set_state_env(monkeypatch, st)
        ev_caps = effective_capabilities(profile=DeploymentProfile.EVERFLOW)
        dfa_leg = ca_mod.assemble_text(dfa_raw, path=dfa_path, capabilities=ev_caps)
        assert "用同样的 `route`、`operation`、`ticker`、`limit` 再调用" in dfa_leg
        assert "A 股和港股列表来自 `finance` 的 `cn-hk` `filings`" in dfa_leg
        assert "dalton_cnhk" not in dfa_leg

        hrw_leg = ca_mod.assemble_text(hrw_raw, path=hrw_path, capabilities=ev_caps)
        assert "时间线用 `community`" in hrw_leg
        assert "dalton_community" not in hrw_leg


def test_r3_check_bridge_sh_discord_only_verifies_discord_read_and_legacy_ingest_rejection(
    tmp_path: Path,
) -> None:
    """Codex R2 L11: `check_bridge.sh --mode discord-only` verifies controlled Discord read-message
    success, migrated route rejection (`bridge_mcp_discord_only`), and HTTP 410 `route_migrated` on
    both legacy ingest endpoints (`/wiki/ingest` and `/sales-notes/ingest`)."""
    import io
    import urllib.error
    import urllib.request

    sh_text = (REPO_ROOT / "scripts/dalton/check_bridge.sh").read_text(encoding="utf-8")
    m = re.search(r"<<'PY'\n(.*?)\nPY\s*$", sh_text, re.DOTALL)
    assert m is not None, "Embedded python block not found in check_bridge.sh"
    py_code = m.group(1)

    env_file = tmp_path / "bridge.env"
    env_file.write_text(
        "DALTON_BRIDGE_HOST=127.0.0.1\n"
        "DALTON_BRIDGE_PORT=8960\n"
        "DALTON_BRIDGE_TOKEN=test-mcp-tok\n"
        "DALTON_BRIDGE_ADMIN_TOKEN=test-admin-tok\n"
        "DALTON_DISCORD_HISTORY_CHANNELS=123456789012345678\n",
        encoding="utf-8",
    )
    host_env_file = tmp_path / "host.env"
    host_env_file.write_text(
        "DALTON_RESEARCH_HOST_URL=http://127.0.0.1:8951\n"
        "DALTON_RESEARCH_HOST_TOKEN=test-host-tok\n",
        encoding="utf-8",
    )

    class _FakeResp:
        def __init__(self, body: dict[str, Any], status: int = 200) -> None:
            self._raw = json.dumps(body).encode("utf-8")
            self.status = status

        def read(self) -> bytes:
            return self._raw

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_a: Any) -> bool:
            return False

    def _run_probe(
        *,
        discord_ok: bool = True,
        wiki_ingest_migrated: bool = True,
        sales_ingest_migrated: bool = True,
        alphaengine_rejected: bool = True,
    ) -> list[tuple[str, str]]:
        seen: list[tuple[str, str]] = []

        def _fake_urlopen(req_or_url: Any, timeout: Any = None) -> _FakeResp:
            if isinstance(req_or_url, str):
                url = req_or_url
                data = b""
                method = "GET"
            else:
                url = req_or_url.full_url
                data = req_or_url.data or b""
                method = req_or_url.get_method()
            seen.append((method, url))
            if url.endswith("/healthz"):
                if ":8960" in url:
                    return _FakeResp({"ok": True, "server_version": "1.0", "mcp_mode": "discord_only"})
                return _FakeResp({"ok": True, "draining": False})
            if "/mcp/invalid-token-probe" in url:
                raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(b"{}"))
            if url.endswith("/wiki/ingest"):
                if wiki_ingest_migrated:
                    raise urllib.error.HTTPError(
                        url,
                        410,
                        "Gone",
                        {},
                        io.BytesIO(json.dumps({"ok": False, "error_code": "route_migrated"}).encode("utf-8")),
                    )
                return _FakeResp({"ok": True}, status=200)
            if url.endswith("/sales-notes/ingest"):
                if sales_ingest_migrated:
                    raise urllib.error.HTTPError(
                        url,
                        410,
                        "Gone",
                        {},
                        io.BytesIO(json.dumps({"ok": False, "error_code": "route_migrated"}).encode("utf-8")),
                    )
                return _FakeResp({"ok": True}, status=200)
            req_body = json.loads(data.decode("utf-8"))
            rpc_method = req_body.get("method")
            params = req_body.get("params") or {}
            if ":8960/mcp/" in url:
                if rpc_method == "tools/list":
                    return _FakeResp(
                        {
                            "result": {
                                "tools": [
                                    {
                                        "name": "research",
                                        "inputSchema": {
                                            "properties": {"route": {"enum": ["discord-history"]}}
                                        },
                                    }
                                ]
                            }
                        }
                    )
                args = params.get("arguments") or {}
                route = args.get("route")
                if route == "discord-history":
                    return _FakeResp(
                        {
                            "result": {
                                "isError": not discord_ok,
                                "content": [
                                    {"text": json.dumps({"ok": discord_ok, "messages": []})}
                                ],
                            }
                        }
                    )
                if route == "alphaengine" and not alphaengine_rejected:
                    return _FakeResp(
                        {"result": {"content": [{"text": json.dumps({"ok": True})}]}}
                    )
                return _FakeResp(
                    {
                        "result": {
                            "isError": True,
                            "content": [
                                {
                                    "text": json.dumps(
                                        {"ok": False, "error_code": "bridge_mcp_discord_only"}
                                    )
                                }
                            ],
                        }
                    }
                )
            # Research host (:8951) calls
            if "/mcp/guidepoint" in url:
                return _FakeResp(
                    {
                        "result": {
                            "content": [
                                {
                                    "text": json.dumps(
                                        {
                                            "ok": True,
                                            "status": "ok",
                                            "_sources": [
                                                {
                                                    "document_id": "gp-1",
                                                    "identity": "expert",
                                                    "publisher": "GP",
                                                }
                                            ],
                                        }
                                    )
                                }
                            ]
                        }
                    }
                )
            return _FakeResp(
                {
                    "result": {
                        "content": [
                            {
                                "text": json.dumps(
                                    {
                                        "ok": True,
                                        "status": "ok",
                                        "_sources": [
                                            {"document_id": "d-1", "identity": "wiki"}
                                        ],
                                    }
                                )
                            }
                        ]
                    }
                }
            )

        import os as _os

        fake_lctl_bin = tmp_path / "fake_launchctl_bin"
        fake_lctl_bin.mkdir(exist_ok=True)
        fake_lctl = fake_lctl_bin / "launchctl"
        fake_lctl.write_text(_FAKE_LAUNCHCTL_BRIDGE_LOADED, encoding="utf-8")
        fake_lctl.chmod(0o755)
        orig_argv = list(sys.argv)
        orig_urlopen = urllib.request.urlopen
        orig_path = _os.environ.get("PATH")
        try:
            _os.environ["PATH"] = f"{fake_lctl_bin}:{orig_path or ''}"
            sys.argv = ["check_bridge.py", str(env_file), str(host_env_file), str(REPO_ROOT), "discord-only"]
            urllib.request.urlopen = _fake_urlopen  # type: ignore[assignment]
            exec(compile(py_code, "check_bridge.sh", "exec"), {"__name__": "__main__"})
        finally:
            sys.argv = orig_argv
            urllib.request.urlopen = orig_urlopen
            if orig_path is None:
                _os.environ.pop("PATH", None)
            else:
                _os.environ["PATH"] = orig_path
        return seen

    # 1. All checks pass -> succeeds and verifies both legacy ingest endpoints
    seen_ok = _run_probe()
    seen_urls = [u for _m, u in seen_ok]
    assert any(u.endswith("/wiki/ingest") for u in seen_urls)
    assert any(u.endswith("/sales-notes/ingest") for u in seen_urls)

    # 2. Discord read failure -> fails loudly
    with pytest.raises(AssertionError, match="discord-history"):
        _run_probe(discord_ok=False)

    # 3. Legacy /wiki/ingest still accepting requests -> fails loudly
    with pytest.raises(AssertionError, match="/wiki/ingest"):
        _run_probe(wiki_ingest_migrated=False)

    # 4. Legacy /sales-notes/ingest still accepting requests -> fails loudly
    with pytest.raises(AssertionError, match="/sales-notes/ingest"):
        _run_probe(sales_ingest_migrated=False)

    # 5. Migrated route not rejected -> fails loudly
    with pytest.raises(AssertionError, match="bridge_mcp_discord_only"):
        _run_probe(alphaengine_rejected=False)


# ---------------------------------------------------------------------------
# Round 4 regression tests (Codex R3 items 1-8 + Lead decisions)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r4_standard_sandbox_weekly_plan_without_host_env_or_src_dalton(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Codex R3 Row 5 (High) + Lead decision #1:
    1. Host `tool_overlay.install_tool_modules()` stamps server-resolved `dalton_profile`
       and `dalton_cutover_state` into workspace `mcp_client_config.json`, and
       `_compute_builtin_remote_config_hash()` invalidates warm overlays on cutover flips.
    2. In a standard sandbox subprocess (NO host cutover/profile env vars, NO `src.dalton`
       importable, ONLY `PTC_WORKSPACE_CONFIG` pointing to workspace `mcp_client_config.json`):
       - Unstamped config (no cutover state) defaults to `b3b_steady` (legacy calls, NEVER core,
         and NEVER Batch 4 even if B4 servers appear in config).
       - Stamped `b3b_steady` / rollback emits legacy calls matching `main`.
       - Stamped `b4_forwarding` / `b4_discord_only` emits dedicated Batch 4 calls.
       - Stamped `core_split_public` / `dalton_profile=core` never emits legacy or Everflow B4.
    """
    import os
    import subprocess
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from harness.core.mcp_registry import MCPRegistry
    from harness.core.project_context import ProjectContext
    from harness.core.sandbox import assets as assets_mod
    from harness.core.sandbox import tool_overlay as overlay_mod
    from harness.core.sandbox.sandbox import Sandbox
    from harness.core.tool_generator import ToolFunctionGenerator

    # 1) Verify tool_overlay stamps dalton_profile & dalton_cutover_state into wsConfig
    for state_name, exp_profile, exp_state in (
        ("b3b_steady", "everflow", "b3b_steady"),
        ("b4_forwarding", "everflow", "b4_forwarding"),
        ("b4_discord_only", "everflow", "b4_discord_only"),
        ("core_split_public", "core", "core_split_public"),
    ):
        _set_state_env(monkeypatch, state_name)
        sb = create_autospec(Sandbox, instance=True)
        sb._work_dir = "/workspace"
        sb.config = SimpleNamespace(
            mcp=SimpleNamespace(
                servers=[
                    SimpleNamespace(
                        name="dalton_alphaengine",
                        enabled=True,
                        transport="http",
                        url="http://127.0.0.1:8951/mcp/alphaengine",
                        source="builtin",
                        auth=None,
                    )
                ]
            )
        )
        sb._builtin_servers.return_value = sb.config.mcp.servers
        sb.runtime = SimpleNamespace(upload_files=AsyncMock(), exec=AsyncMock())
        tool_gen = create_autospec(ToolFunctionGenerator, instance=True)
        tool_gen.compose_mcp_client_code.return_value = ""
        tool_gen.generate_client_config.return_value = {
            "servers": {"dalton_alphaengine": {"transport": "http"}}
        }
        tool_gen.generate_workspace_tool_config.return_value = {
            "schema_version": 1,
            "servers": {"dalton_alphaengine": {"enabled": True}},
        }
        tool_gen.generate_tool_module.return_value = ""
        tool_gen.generate_tool_documentation.return_value = ""
        sb.tool_generator = tool_gen
        sb._upload_files_call = AsyncMock()
        sb._exec_call = AsyncMock(
            return_value=SimpleNamespace(
                stdout=json.dumps(
                    {
                        "status": "ok",
                        "unionVersion": 1,
                        "configVersion": 1,
                        "unionServers": ["dalton_alphaengine"],
                    }
                ),
                stderr="",
                exit_code=0,
            )
        )
        reg = create_autospec(MCPRegistry, instance=True)
        reg.get_all_tools.return_value = {
            "dalton_alphaengine": [SimpleNamespace(name="search_library", input_schema={})]
        }
        reg.failed_builtin_remote = {}
        await overlay_mod.install_tool_modules(
            sb,
            project=ProjectContext("ws-1", "proj-1"),
            mcp_registry=reg,
        )
        uploads = sb._upload_files_call.await_args_list[0].args[0]
        union_args = json.loads(next(body for body, path in uploads if ".union_args." in path))
        assert union_args["wsConfig"]["dalton_profile"] == exp_profile
        assert union_args["wsConfig"]["dalton_cutover_state"] == exp_state

    # Verify remote built-in hash changes between b4_forwarding and b4_discord_only
    sb_hash = create_autospec(Sandbox, instance=True)
    sb_hash._builtin_servers.return_value = [
        SimpleNamespace(
            name="dalton_alphaengine",
            enabled=True,
            transport="http",
            url="http://127.0.0.1:8951/mcp/alphaengine",
            auth=None,
        )
    ]
    _set_state_env(monkeypatch, "b4_forwarding")
    h_fwd = assets_mod._compute_builtin_remote_config_hash(sb_hash)
    _set_state_env(monkeypatch, "b4_discord_only")
    h_disc = assets_mod._compute_builtin_remote_config_hash(sb_hash)
    assert h_fwd and h_disc and h_fwd != h_disc

    # 2) Run real weekly `plan` scripts in a clean standard-sandbox subprocess
    #    (NO host cutover/profile env vars, NO `src.dalton` importable)
    def _run_sandbox_plan(script_rel: str, cli_args: list[str], mcp_cfg: dict[str, Any]) -> dict[str, Any]:
        cfg_file = tmp_path / f"mcp_{abs(hash((script_rel, json.dumps(mcp_cfg, sort_keys=True))))}.json"
        cfg_file.write_text(json.dumps(mcp_cfg), encoding="utf-8")
        # Minimal clean env mimicking a standard sandbox container
        clean_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(tmp_path),
            "PTC_WORKSPACE_CONFIG": str(cfg_file),
        }
        # Confirm `src.dalton` is NOT importable in this subprocess environment
        probe_src = subprocess.run(
            [sys.executable, "-I", "-c", "import src.dalton"],
            cwd=str(tmp_path),
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert probe_src.returncode != 0, "Test must run without importable src.dalton"

        proc = subprocess.run(
            [sys.executable, "-I", str(REPO_ROOT / script_rel), *cli_args],
            cwd=str(tmp_path),
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, f"{script_rel} failed: {proc.stdout}\n{proc.stderr}"
        return json.loads(proc.stdout)

    hrw_rel = "plugins/dalton/skills/dalton-humanoid-robot-weekly/scripts/humanoid_robot_weekly.py"
    mw_rel = "plugins/dalton/skills/dalton-mark-weekly-newenergy/scripts/mark_weekly.py"

    # (a) Unstamped workspace config (legacy sandbox, no dalton_cutover_state) -> b3b_steady (legacy!)
    hrw_unstamped = _run_sandbox_plan(
        hrw_rel,
        ["--json", "plan", "--as-of", "2026-11-29"],
        {"schema_version": 1, "servers": {"researchdata": {"enabled": True}}},
    )
    assert hrw_unstamped["tool_calls"]["x_timeline"][0].get("route") == "x-timeline"
    assert "connector" not in hrw_unstamped["tool_calls"]["x_timeline"][0]

    mw_unstamped = _run_sandbox_plan(
        mw_rel,
        ["--workspace-dir", str(tmp_path), "--json", "plan", "--end", "2026-11-29"],
        {"schema_version": 1, "servers": {"researchdata": {"enabled": True}}},
    )
    assert mw_unstamped["alphaengine"][0]["call"]["route"] == "alphaengine"
    assert mw_unstamped["alphaengine"][0]["call"]["operation"] == "search_library"
    assert mw_unstamped["get_document"]["call"]["route"] == "alphaengine"
    assert mw_unstamped["get_document"]["call"]["operation"] == "get_document"

    # (b) Unstamped config with ONLY B4 servers (no dalton_cutover_state) -> still defaults to b3b_steady!
    hrw_unstamped_b4 = _run_sandbox_plan(
        hrw_rel,
        ["--json", "plan", "--as-of", "2026-11-29"],
        {"schema_version": 1, "servers": {"dalton_community": {"enabled": True}}},
    )
    assert hrw_unstamped_b4["tool_calls"]["x_timeline"][0].get("unavailable") is True
    assert "route" not in hrw_unstamped_b4["tool_calls"]["x_timeline"][0]

    # (c) Stamped b3b_steady / rollback (even with stale B4 entries + researchdata) -> legacy!
    hrw_rollback = _run_sandbox_plan(
        hrw_rel,
        ["--json", "plan", "--as-of", "2026-11-29"],
        {
            "schema_version": 1,
            "dalton_profile": "everflow",
            "dalton_cutover_state": "b3b_steady",
            "servers": {
                "researchdata": {"enabled": True},
                "dalton_community": {"enabled": True},
            },
        },
    )
    assert hrw_rollback["tool_calls"]["x_timeline"][0].get("route") == "x-timeline"
    assert "connector" not in hrw_rollback["tool_calls"]["x_timeline"][0]

    # (d) Stamped b4_forwarding & b4_discord_only -> dedicated Batch 4 calls!
    for b4_st in ("b4_forwarding", "b4_discord_only"):
        hrw_b4 = _run_sandbox_plan(
            hrw_rel,
            ["--json", "plan", "--as-of", "2026-11-29"],
            {
                "schema_version": 1,
                "dalton_profile": "everflow",
                "dalton_cutover_state": b4_st,
                "servers": {"dalton_community": {"enabled": True}},
            },
        )
        assert hrw_b4["tool_calls"]["x_timeline"][0].get("connector") == "dalton_community"
        assert hrw_b4["tool_calls"]["x_timeline"][0].get("tool") == "x_timeline"
        assert hrw_b4["tool_calls"]["x_timeline"][0].get("unavailable") is not True

        mw_b4 = _run_sandbox_plan(
            mw_rel,
            ["--workspace-dir", str(tmp_path), "--json", "plan", "--end", "2026-11-29"],
            {
                "schema_version": 1,
                "dalton_profile": "everflow",
                "dalton_cutover_state": b4_st,
                "servers": {"dalton_alphaengine": {"enabled": True}},
            },
        )
        assert mw_b4["alphaengine"][0]["call"]["server"] == "dalton_alphaengine"
        assert mw_b4["alphaengine"][0]["call"]["tool"] == "search_library"
        assert mw_b4["get_document"]["server"] == "dalton_alphaengine"
        assert mw_b4["get_document"]["tool"] == "get_document"

    # (e) Stamped core_split_public -> unavailable (never legacy, never Everflow B4)
    hrw_core = _run_sandbox_plan(
        hrw_rel,
        ["--json", "plan", "--as-of", "2026-11-29"],
        {
            "schema_version": 1,
            "dalton_profile": "core",
            "dalton_cutover_state": "core_split_public",
            "servers": {"dalton_sec": {"enabled": True}},
        },
    )
    assert hrw_core["tool_calls"]["x_timeline"][0].get("unavailable") is True


def test_r4_core_discord_history_gating_and_package_export(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Lane 277 Step 3: Core mounts `dalton_discord_history` / `dalton-discord-history` iff
    `CHANNEL_DISCORD` is enabled and `DALTON_DISCORD_HISTORY_MCP_URL` is a valid HTTP(S) URL
    (default empty URL stays unmounted), and `package_release.sh` / `check_core_release_package.py`
    ship and scan `plugins/dalton_discord_history` as a public plugin."""
    import subprocess
    from src.dalton.capabilities import (
        is_bundled_plugin_enabled_by_capability,
        is_mcp_server_enabled_by_capability,
    )

    _set_state_env(monkeypatch, "core_split_public")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "true")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "true")

    # Default empty URL in Core -> unmounted
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is False
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is False

    # Valid DALTON_DISCORD_HISTORY_MCP_URL + CHANNEL_DISCORD -> mounted in Core
    monkeypatch.setenv(
        "DALTON_DISCORD_HISTORY_MCP_URL", "https://channel-gateway.example.com/mcp/discord-history"
    )
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is True
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is True

    # CHANNEL_DISCORD off -> unmounted even with valid URL
    monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "false")
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is False
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is False

    export_dir = tmp_path / "core_pkg_r4"
    proc = subprocess.run(
        [
            "bash",
            str(REPO_ROOT / "scripts/standalone/package_release.sh"),
            "--ref",
            "HEAD",
            "--output",
            str(export_dir),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"package_release.sh failed:\n{proc.stdout}\n{proc.stderr}"
    assert (export_dir / "plugins" / "dalton_discord_history").is_dir()

    checker = _load_module(
        "_r4_core_pkg_checker",
        REPO_ROOT / "scripts/dalton/ops/check_core_release_package.py",
    )
    clean_rep = checker.check_core_release_package(repo_root=REPO_ROOT, export_dir=export_dir)
    assert clean_rep.ok is True
    assert "plugins/dalton_discord_history" not in checker.EXPORT_FORBIDDEN_PATHS
    assert "plugins/dalton_discord_history" in checker.PUBLIC_MIGRATED_SOURCE_DIRS
    assert "plugins/dalton_discord_history" in checker.EXPORT_MIGRATED_TARGETS


def test_r4_content_assembly_b4_partial_and_zero_commercial_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R3 Row 10 (Medium):
    In Batch 4 cutover states (`b4_forwarding` / `b4_discord_only`), `batch4_connectors` selects
    the B4 branch while individual connector capabilities gate each tool's instructions:
    - Partial mount (only `dalton_alphaengine` discovered): humanoid-robot-weekly keeps
      `dalton_alphaengine.get_document`, hides unmounted `dalton_community.x_timeline` behind a
      gap notice, and NEVER emits retired legacy calls.
    - Zero commercial connectors discovered (only public `dalton_sec` + `dalton_discord_history`):
      humanoid-robot-weekly emits gap notices for both AlphaEngine and Community and NEVER falls
      back to retired legacy `research(route="alphaengine", ...)` or `community(route="x-timeline", ...)`.
    - `b3b_steady` / rollback still emits legacy calls byte-for-byte identical to `main`.
    """
    from src.dalton.profile import DeploymentProfile

    hrw_path = REPO_ROOT / "plugins/dalton/skills/dalton-humanoid-robot-weekly/SKILL.md"
    hrw_raw = hrw_path.read_text(encoding="utf-8")

    for state_name in ("b4_forwarding", "b4_discord_only"):
        _set_state_env(monkeypatch, state_name)
        ev_caps = effective_capabilities(profile=DeploymentProfile.EVERFLOW)

        # 1. Partial discovery: ONLY dalton_alphaengine mounted (dalton_community absent)
        partial = ca_mod.assemble_text(
            hrw_raw,
            path=hrw_path,
            capabilities=ev_caps,
            discovered_servers={
                "dalton_alphaengine": {"enabled": True, "tools": ["search_library", "get_document"]},
            },
        )
        assert "dalton_alphaengine.get_document" in partial
        assert "dalton_community.x_timeline" not in partial
        assert "未挂载 `dalton_community`" in partial
        assert 'route="x-timeline"' not in partial
        assert 'route="alphaengine"' not in partial

        # 2. Zero commercial connectors (only dalton_sec + dalton_discord_history)
        zero_comm = ca_mod.assemble_text(
            hrw_raw,
            path=hrw_path,
            capabilities=ev_caps,
            discovered_servers={
                "dalton_sec": {"enabled": True, "tools": ["list_filings"]},
                "dalton_discord_history": {"enabled": True, "tools": ["research"]},
            },
        )
        assert "dalton_alphaengine.get_document" not in zero_comm
        assert "dalton_community.x_timeline" not in zero_comm
        assert "未挂载 `dalton_alphaengine`" in zero_comm
        assert "未挂载 `dalton_community`" in zero_comm
        assert 'route="x-timeline"' not in zero_comm
        assert 'route="alphaengine"' not in zero_comm

    # 3. b3b_steady / rollback keeps legacy calls
    _set_state_env(monkeypatch, "b3b_steady")
    ev_caps_steady = effective_capabilities(profile=DeploymentProfile.EVERFLOW)
    steady = ca_mod.assemble_text(
        hrw_raw,
        path=hrw_path,
        capabilities=ev_caps_steady,
        discovered_servers={"researchdata": {"enabled": True, "tools": ["research", "community"]}},
    )
    assert 'research(route="alphaengine", operation="get_document"' in steady
    assert 'route="x-timeline"' in steady
    assert "dalton_community.x_timeline" not in steady


def test_r6_migrate_automation_plan_lists_suspected_refs_including_codex_cases() -> None:
    """Round 6 propose-and-confirm scanner coverage:
    1. Codex #1a: structured legacy JSON request inside instruction JSON fence and
       `additional_context` string (`{"tool":"research","arguments":{"route":"alphaengine",...}}`).
    2. Codex #1b: unpacked kwargs call `research(**{"route":"alphaengine",...})`.
    3. Codex #2: original-name import `from tools.researchdata import research` in block 1
       followed by value usage `lookup = research` in block 2.
    4. Exact 1-based line numbers on original text (multi-line import + line 9 call reports line 9).
    5. Dynamic route in `additional_context`, cross-block `rd.research`, structured JSON dict,
       non-Python bash fence, and parameter rename suggestions (`x-timeline` limit->count).
    6. String literal `web_search(query="APIs with route=default")` is not misclassified as a
       `route=` keyword call, and clean migrated tasks (`dalton_sec` + `dalton_discord_history`)
       are not flagged.
    """
    mig = _load_module(
        "_r6_migrate_scanner",
        REPO_ROOT / "scripts/dalton/ops/prod/migrate_automation_instructions_b4.py",
    )

    codex1_inst = (
        '先拉一致预期：finance(route="estimates", operation="consensus", ticker="NVDA")\n'
        "再按下列 JSON 模板请求：\n"
        "```json\n"
        '{"tool": "research", "arguments": {"route": "alphaengine", "query": "NVDA"}}\n'
        "```\n"
        '或通过解包调用：research(**{"route": "alphaengine", "query": "NVDA"})\n'
    )
    codex2_inst = (
        "步骤 1\n"
        "```python\n"
        "from tools.researchdata import research\n"
        'r1 = research(route="alphaengine", operation="search_library", query="NVDA")\n'
        "```\n"
        "步骤 2\n"
        "```python\n"
        "lookup = research\n"
        "```\n"
    )
    multiline_ctx_code = (
        "from tools.researchdata import (\n"
        "    finance,\n"
        "    research,\n"
        ")\n"
        "# comment line 5\n"
        "# comment line 6\n"
        "# comment line 7\n"
        'est = finance(route="estimates", ticker="NVDA")\n'
        'docs = research(route=source_route, query="NVDA")\n'
    )
    cross_block_inst = (
        "```python\n"
        "from tools import researchdata as rd\n"
        'est = rd.finance(route="estimates", operation="consensus", ticker="NVDA")\n'
        "```\n"
        "```python\n"
        'docs = rd.research(route="alphaengine", operation="search_library", query="NVDA")\n'
        "```\n"
    )

    rows = [
        _sample_automation_row(
            "auto-codex-1",
            instruction=codex1_inst,
            additional_context={
                "json_str": '{"tool":"research","arguments":{"route":"alphaengine","query":"AAPL"}}',
            },
        ),
        _sample_automation_row(
            "auto-codex-2",
            instruction=codex2_inst,
            additional_context=None,
        ),
        _sample_automation_row(
            "auto-line9",
            instruction='web_search(query="APIs with route=default")',
            additional_context={"script": multiline_ctx_code},
        ),
        _sample_automation_row(
            "auto-cross-block-and-struct",
            instruction=cross_block_inst,
            additional_context={
                "requests": [
                    {"route": "alphaengine", "operation": "search_library", "query": "NVDA"},
                ],
                "x_hint": 'researchdata.community(route="x-timeline", operation="tweets", handle="alice", limit=5, start="2026-01-01", end="2026-01-07")',
            },
        ),
        _sample_automation_row(
            "auto-clean-web-search",
            instruction=(
                'web_search(query="APIs with route=default")\n'
                'dalton_sec.list_filings(ticker="NVDA", forms="10-K")\n'
                'dalton_discord_history.research(route="discord-history", operation="list_messages", channel_id="c1")'
            ),
            additional_context={"note": "already migrated"},
        ),
    ]

    plan = mig.plan_migration_from_rows(rows, plan_id="b4-r6-scan")
    assert plan["total_scanned"] == 5
    assert plan["total_flagged"] == 4
    by_id = {r["automation_id"]: r for r in plan["rows"]}
    assert set(by_id.keys()) == {
        "auto-codex-1",
        "auto-codex-2",
        "auto-line9",
        "auto-cross-block-and-struct",
    }
    assert all(r["decision"] == "pending" for r in plan["rows"])

    # Codex #1a & #1b: JSON structured request in instruction + additional_context string + `**` call
    c1_refs = by_id["auto-codex-1"]["suspected_references"]
    assert any(
        ref["field"] == "instruction"
        and ref["line"] == 4
        and ref["kind"] == "structured_request"
        and "alphaengine" in ref["snippet"]
        for ref in c1_refs
    ), c1_refs
    assert any(
        ref["field"] == "instruction"
        and ref["line"] == 6
        and ref["kind"] == "legacy_call"
        and "research(**" in ref["snippet"]
        for ref in c1_refs
    ), c1_refs
    assert any(
        ref["field"] == "additional_context[$.json_str]"
        and ref["line"] == 1
        and ref["kind"] == "structured_request"
        and "alphaengine" in ref["snippet"]
        for ref in c1_refs
    ), c1_refs

    # Codex #2: `lookup = research` on line 8 is listed as a value reference to imported `research`
    c2_refs = by_id["auto-codex-2"]["suspected_references"]
    assert any(
        ref["field"] == "instruction"
        and ref["line"] == 8
        and ref["kind"] == "alias_ref"
        and "lookup = research" in ref["snippet"]
        for ref in c2_refs
    ), c2_refs

    # Codex #3 & #4: `web_search(query="APIs with route=default")` is NOT flagged; line 9 stays line 9
    l9_refs = by_id["auto-line9"]["suspected_references"]
    assert not any(ref["field"] == "instruction" for ref in l9_refs), l9_refs
    assert any(
        ref["field"] == "additional_context[$.script]"
        and ref["line"] == 9
        and "source_route" in ref["snippet"]
        for ref in l9_refs
    ), l9_refs

    # Cross-block alias, structured dict in additional_context, and x-timeline param rename suggestion
    cb_row = by_id["auto-cross-block-and-struct"]
    assert any(
        ref["field"] == "instruction" and "rd.research" in ref["snippet"]
        for ref in cb_row["suspected_references"]
    )
    assert any(
        ref["field"] == "additional_context[$.requests[0]]"
        and ref["kind"] == "structured_request"
        for ref in cb_row["suspected_references"]
    )
    assert (
        cb_row["suggested_additional_context"]["x_hint"]
        == 'dalton_community.x_timeline(operation="tweets", handle="alice", count=5, since="2026-01-01", until="2026-01-07")'
    )


def test_r5_short_screen_four_dimensions_b3b_steady_public_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R4 Medium:
    In `b3b_steady`, `dalton-short-screen/references/four-dimensions.md` must match `main` when
    workspace MCP discovery omits `researchdata` (even though `community_sources` defaults on
    in Everflow): it must emit `web_search` / `x_search` public fallbacks and NEVER instruct the
    agent to call `researchdata.community(...)`.
    In Batch 4 states (`b4_forwarding` / `b4_discord_only`), `community_sources` gates dedicated
    `dalton_community.*` calls vs public fallbacks.
    """
    from src.dalton.profile import DeploymentProfile

    fd_path = REPO_ROOT / "plugins/dalton/skills/dalton-short-screen/references/four-dimensions.md"
    fd_raw = fd_path.read_text(encoding="utf-8")

    # 1. b3b_steady WITHOUT `researchdata` in discovered_servers (Everflow default keeps community_sources on)
    _set_state_env(monkeypatch, "b3b_steady")
    ev_caps_steady = effective_capabilities(profile=DeploymentProfile.EVERFLOW)
    assert CapabilityId.RESEARCHDATA_BRIDGE in ev_caps_steady
    assert CapabilityId.COMMUNITY_SOURCES in ev_caps_steady
    steady_no_rd = ca_mod.assemble_text(
        fd_raw,
        path=fd_path,
        capabilities=ev_caps_steady,
        discovered_servers={
            "dalton_sec": {"enabled": True, "tools": ["list_filings", "get_company_facts"]},
        },
    )
    assert "researchdata.community" not in steady_no_rd
    assert "dalton_community." not in steady_no_rd
    assert "Blind OR Glassdoor OR PayScale OR Levels.fyi OR WARN layoffs" in steady_no_rd
    assert 'x_search(query=\'"{COMPANY}" (fraud OR short OR "red flag")\'' in steady_no_rd

    # 2. b3b_steady WITH `researchdata` in discovered_servers -> legacy `researchdata.community`
    steady_with_rd = ca_mod.assemble_text(
        fd_raw,
        path=fd_path,
        capabilities=ev_caps_steady,
        discovered_servers={
            "researchdata": {"enabled": True, "tools": ["research", "finance", "community"]},
        },
    )
    assert 'researchdata.community(route="employee", operation="blind"' in steady_with_rd
    assert 'researchdata.community(route="x-timeline", operation="search"' in steady_with_rd
    assert 'researchdata.community(route="last30days", operation="search"' in steady_with_rd
    assert "dalton_community." not in steady_with_rd

    # 3. Batch 4 cutover states: `community_sources` gates `dalton_community` vs public fallback
    for state_name in ("b4_forwarding", "b4_discord_only"):
        _set_state_env(monkeypatch, state_name)
        ev_caps_b4 = effective_capabilities(profile=DeploymentProfile.EVERFLOW)

        b4_with_comm = ca_mod.assemble_text(
            fd_raw,
            path=fd_path,
            capabilities=ev_caps_b4,
            discovered_servers={
                "dalton_community": {"enabled": True, "tools": ["employee", "x_timeline", "last30days"]},
            },
        )
        assert 'dalton_community.employee(operation="blind"' in b4_with_comm
        assert 'dalton_community.x_timeline(operation="search"' in b4_with_comm
        assert 'dalton_community.last30days(operation="search"' in b4_with_comm
        assert "researchdata.community" not in b4_with_comm

        b4_no_comm = ca_mod.assemble_text(
            fd_raw,
            path=fd_path,
            capabilities=ev_caps_b4,
            discovered_servers={
                "dalton_sec": {"enabled": True, "tools": ["list_filings"]},
            },
        )
        assert "dalton_community." not in b4_no_comm
        assert "researchdata.community" not in b4_no_comm
        assert "Blind OR Glassdoor OR PayScale OR Levels.fyi OR WARN layoffs" in b4_no_comm
        assert 'x_search(query=\'"{COMPANY}" (fraud OR short OR "red flag")\'' in b4_no_comm


@pytest.mark.asyncio
async def test_r7_migrate_automation_concurrent_processes_flock_and_archive_merge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 7 Item 1 (High):
    1. Two concurrent OS processes attempting `--apply` (and `--rollback`) against the same
       `archive_dir` are mutually excluded via `fcntl.flock`: the second process immediately
       exits non-zero without overwriting the archive or touching the database.
    2. Sequential staged applies sharing the same `plan_id` (copy 1 confirms `auto-1`,
       copy 2 confirms `auto-2`) persist via read-existing -> merge -> atomic-replace so
       neither task's pre-change archive record is lost and rollback restores both.
    """
    mig = _load_module(
        "_r7_mig_flock",
        REPO_ROOT / "scripts/dalton/ops/prod/migrate_automation_instructions_b4.py",
    )

    rows = [
        _sample_automation_row(
            "auto-1",
            user_id="u-1",
            name="Task One",
            instruction='调用 researchdata.finance(route="estimates", ticker="NVDA")',
            additional_context=None,
        ),
        _sample_automation_row(
            "auto-2",
            user_id="u-2",
            name="Task Two",
            instruction='调用 researchdata.macro(route="market-regime", operation="snapshot")',
            additional_context=None,
        ),
    ]
    base_plan = mig.plan_migration_from_rows(rows, plan_id="b4-r7-flock")
    plan_copy_1 = copy.deepcopy(base_plan)
    plan_copy_2 = copy.deepcopy(base_plan)
    for r in plan_copy_1["rows"]:
        if r["automation_id"] == "auto-1":
            r["decision"] = "apply"
    for r in plan_copy_2["rows"]:
        if r["automation_id"] == "auto-2":
            r["decision"] = "apply"

    archive_dir = tmp_path / "snapshots"
    plan1_path = tmp_path / "plan_copy_1.json"
    plan2_path = tmp_path / "plan_copy_2.json"
    plan1_path.write_text(json.dumps(plan_copy_1, ensure_ascii=False), encoding="utf-8")
    plan2_path.write_text(json.dumps(plan_copy_2, ensure_ascii=False), encoding="utf-8")

    # 1. Real two-process concurrency check using `fcntl.flock`
    locked_marker = tmp_path / "holder_locked.flag"
    release_marker = tmp_path / "holder_release.flag"
    script_path = REPO_ROOT / "scripts/dalton/ops/prod/migrate_automation_instructions_b4.py"

    holder_code = (
        "import asyncio, copy, importlib.util, json, sys, time\n"
        "from contextlib import asynccontextmanager\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
        f"spec = importlib.util.spec_from_file_location('_mig_hold', {str(script_path)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        f"plan = json.loads(Path({str(plan1_path)!r}).read_text(encoding='utf-8'))\n"
        "row1 = plan['rows'][0]\n"
        "db_row = {\n"
        "    'automation_id': row1['automation_id'],\n"
        "    'user_id': row1['user_id'],\n"
        "    'workspace_id': row1['workspace_id'],\n"
        "    'name': row1['name'],\n"
        "    'status': 'active',\n"
        "    'config_version': 1,\n"
        "    'active_version': 1,\n"
        "    'instruction': row1['original_instruction'],\n"
        "    'additional_context': row1['original_additional_context'],\n"
        "    'audit_history': [],\n"
        "    'deleted_at': None,\n"
        "}\n"
        "class _Cur:\n"
        "    def __init__(self): self.rowcount = 1; self._res = None\n"
        "    async def execute(self, sql, params=None):\n"
        "        s = ' '.join(sql.split())\n"
        "        if 'FOR UPDATE' in s:\n"
        f"            Path({str(locked_marker)!r}).write_text('locked', encoding='utf-8')\n"
        "            deadline = time.monotonic() + 15.0\n"
        f"            while not Path({str(release_marker)!r}).exists() and time.monotonic() < deadline:\n"
        "                time.sleep(0.02)\n"
        "            self._res = copy.deepcopy(db_row)\n"
        "        elif s.startswith('UPDATE automations'):\n"
        "            db_row['instruction'] = params[0]\n"
        "            db_row['additional_context'] = params[1].obj if params[1] is not None else None\n"
        "            db_row['config_version'] = params[2]\n"
        "            db_row['active_version'] = params[3]\n"
        "            db_row['audit_history'] = params[5].obj\n"
        "            self.rowcount = 1\n"
        "        else:\n"
        "            self._res = copy.deepcopy(db_row)\n"
        "    async def fetchone(self): return self._res\n"
        "class _Conn:\n"
        "    @asynccontextmanager\n"
        "    async def transaction(self): yield\n"
        "    @asynccontextmanager\n"
        "    async def cursor(self, row_factory=None): yield _Cur()\n"
        "async def _fake_lock_pref(uid, *, conn, notify_storage_mode='legacy'): return {}\n"
        "async def _fake_hist(locked, upd, **kw):\n"
        "    cv = int(locked.get('config_version') or 1) + 1\n"
        "    hist = list(locked.get('audit_history') or [])\n"
        "    hist.append({'action': kw['action'], 'config_version': cv})\n"
        "    return {'config_version': cv, 'active_version': cv, 'updated_by': kw['actor_user_id'], 'audit_history': hist}, False\n"
        "mod.lock_and_fetch_user_preferences_for_snapshot = _fake_lock_pref\n"
        "mod.prepare_update_history_columns = _fake_hist\n"
        f"asyncio.run(mod.apply_migration_plan(plan, archive_dir=Path({str(archive_dir)!r}), conn=_Conn()))\n"
    )
    contender_apply_code = (
        "import asyncio, importlib.util, json, sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
        f"spec = importlib.util.spec_from_file_location('_mig_c1', {str(script_path)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        f"plan = json.loads(Path({str(plan2_path)!r}).read_text(encoding='utf-8'))\n"
        f"asyncio.run(mod.apply_migration_plan(plan, archive_dir=Path({str(archive_dir)!r})))\n"
    )
    contender_rollback_code = (
        "import asyncio, importlib.util, sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
        f"spec = importlib.util.spec_from_file_location('_mig_c2', {str(script_path)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        f"asyncio.run(mod.rollback_migration_archive({{}}, report_dir=Path({str(tmp_path / 'reports')!r}), lock_dir=Path({str(archive_dir)!r})))\n"
    )

    holder_proc = subprocess.Popen(
        [sys.executable, "-c", holder_code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        while not locked_marker.exists() and time.monotonic() < deadline:
            assert holder_proc.poll() is None, (
                f"Holder exited early: {holder_proc.communicate()}"
            )
            time.sleep(0.02)
        assert locked_marker.exists(), "Holder process did not acquire flock in time"

        # Second process attempting `--apply` while lock is held MUST fail immediately
        res_apply = subprocess.run(
            [sys.executable, "-c", contender_apply_code],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert res_apply.returncode != 0
        assert "Another migration instance is already running" in res_apply.stderr

        # Second process attempting `--rollback` against same lock_dir MUST also fail immediately
        res_rb = subprocess.run(
            [sys.executable, "-c", contender_rollback_code],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert res_rb.returncode != 0
        assert "Another migration instance is already running" in res_rb.stderr
    finally:
        release_marker.write_text("go", encoding="utf-8")
        out_h, err_h = holder_proc.communicate(timeout=10)
    assert holder_proc.returncode == 0, f"Holder failed: {out_h}\n{err_h}"

    # 2. Sequential staged applies sharing `plan_id` merge into archive without overwriting prior records
    fake_db = _FakePgConn(rows)

    async def _fake_lock_pref(uid: str, *, conn: Any, notify_storage_mode: str | None = "legacy") -> dict[str, Any]:
        conn.lock_events.append(f"user_preferences:{uid}")
        return {}

    monkeypatch.setattr(
        mig,
        "lock_and_fetch_user_preferences_for_snapshot",
        create_autospec(mig.lock_and_fetch_user_preferences_for_snapshot, side_effect=_fake_lock_pref),
    )

    r1 = await mig.apply_migration_plan(plan_copy_1, archive_dir=archive_dir, conn=fake_db)
    assert r1["updated_automation_ids"] == ["auto-1"]
    arch_path = Path(r1["archive_path"])
    arch_after_1 = json.loads(arch_path.read_text(encoding="utf-8"))
    assert [r["automation_id"] for r in arch_after_1["rows"]] == ["auto-1"]

    r2 = await mig.apply_migration_plan(plan_copy_2, archive_dir=archive_dir, conn=fake_db)
    assert r2["archive_reused"] is True
    assert r2["updated_automation_ids"] == ["auto-2"]
    arch_after_2 = json.loads(arch_path.read_text(encoding="utf-8"))
    assert [r["automation_id"] for r in arch_after_2["rows"]] == ["auto-1", "auto-2"]
    assert arch_after_2["archive_sha256"] == mig.compute_archive_sha256(arch_after_2)
    # Preserve auto-1's original record verbatim
    assert arch_after_2["rows"][0] == arch_after_1["rows"][0]

    # Idempotent retry of plan_copy_2 succeeds and keeps both archive records intact
    r2_retry = await mig.apply_migration_plan(plan_copy_2, archive_dir=archive_dir, conn=fake_db)
    assert r2_retry["updated_count"] == 0
    assert r2_retry["skipped_already_migrated_count"] == 1

    # Rollback from merged archive restores BOTH auto-1 and auto-2 cleanly
    rb_report = await mig.rollback_migration_archive(
        arch_after_2,
        report_dir=archive_dir,
        conn=fake_db,
    )
    assert rb_report["restored_count"] == 2
    assert {r["automation_id"] for r in rb_report["restored_rows"]} == {"auto-1", "auto-2"}
    assert fake_db.rows["auto-1"]["instruction"] == rows[0]["instruction"]
    assert fake_db.rows["auto-2"]["instruction"] == rows[1]["instruction"]


@pytest.mark.asyncio
async def test_r7_migrate_automation_drifted_row_restored_retry_merges_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 7 Item 2 (Medium):
    A task skipped on first `--apply` due to original digest mismatch is applied normally
    (with its pre-change record appended to the existing archive and `archive_sha256`
    updated) when retried after its live DB value returns to the plan's original value.
    """
    mig = _load_module(
        "_r7_mig_drift_recover",
        REPO_ROOT / "scripts/dalton/ops/prod/migrate_automation_instructions_b4.py",
    )

    rows = [
        _sample_automation_row(
            "auto-1",
            user_id="u-1",
            name="Stable Task",
            instruction='调用 researchdata.finance(route="estimates", ticker="NVDA")',
            additional_context=None,
        ),
        _sample_automation_row(
            "auto-2",
            user_id="u-2",
            name="Temporarily Drifted Task",
            instruction='调用 researchdata.macro(route="market-regime", operation="snapshot")',
            additional_context={"note": "orig"},
        ),
    ]
    plan = mig.plan_migration_from_rows(rows, plan_id="b4-r7-drift-recover")
    for r in plan["rows"]:
        r["decision"] = "apply"

    fake_db = _FakePgConn(rows)
    orig_auto2_inst = fake_db.rows["auto-2"]["instruction"]

    async def _fake_lock_pref(uid: str, *, conn: Any, notify_storage_mode: str | None = "legacy") -> dict[str, Any]:
        conn.lock_events.append(f"user_preferences:{uid}")
        return {}

    monkeypatch.setattr(
        mig,
        "lock_and_fetch_user_preferences_for_snapshot",
        create_autospec(mig.lock_and_fetch_user_preferences_for_snapshot, side_effect=_fake_lock_pref),
    )

    # Run 1: auto-2 drifted -> auto-1 applied & archived, auto-2 skipped
    fake_db.rows["auto-2"]["instruction"] = "临时漂移内容"
    archive_dir = tmp_path / "drift_recover_snaps"
    r1 = await mig.apply_migration_plan(plan, archive_dir=archive_dir, conn=fake_db)
    assert r1["updated_automation_ids"] == ["auto-1"]
    assert r1["skipped_drifted_count"] == 1
    assert r1["skipped_drifted_rows"][0]["automation_id"] == "auto-2"
    arch_path = Path(r1["archive_path"])
    arch1 = json.loads(arch_path.read_text(encoding="utf-8"))
    assert [r["automation_id"] for r in arch1["rows"]] == ["auto-1"]
    assert arch1["skipped_drifted_ids"] == ["auto-2"]

    # Restore auto-2 back to the plan's original value, then retry with the EXACT SAME plan
    fake_db.rows["auto-2"]["instruction"] = orig_auto2_inst
    r2 = await mig.apply_migration_plan(plan, archive_dir=archive_dir, conn=fake_db)
    assert r2["archive_reused"] is True
    assert r2["updated_automation_ids"] == ["auto-2"]
    assert r2["skipped_automation_ids"] == ["auto-1"]
    assert r2["skipped_drifted_count"] == 0
    assert "dalton_market_regime.snapshot()" in fake_db.rows["auto-2"]["instruction"]

    arch2 = json.loads(arch_path.read_text(encoding="utf-8"))
    assert [r["automation_id"] for r in arch2["rows"]] == ["auto-1", "auto-2"]
    assert arch2["skipped_drifted_ids"] == []
    assert arch2["archive_sha256"] == mig.compute_archive_sha256(arch2)
    assert arch2["rows"][0] == arch1["rows"][0]

    # Run 3: idempotent retry skips both
    r3 = await mig.apply_migration_plan(plan, archive_dir=archive_dir, conn=fake_db)
    assert r3["updated_count"] == 0
    assert r3["skipped_already_migrated_count"] == 2
    assert r3["skipped_drifted_count"] == 0

    # Rollback restores BOTH auto-1 and auto-2 using the merged archive
    rb = await mig.rollback_migration_archive(arch2, expected_plan=plan, report_dir=archive_dir, conn=fake_db)
    assert rb["restored_count"] == 2
    assert fake_db.rows["auto-1"]["instruction"] == rows[0]["instruction"]
    assert fake_db.rows["auto-2"]["instruction"] == orig_auto2_inst


def test_r7_migrate_automation_tools_call_params_name_and_nested_context_scan() -> None:
    """Round 7 Items 3 & 4 (Medium):
    3. Scan catches JSON-RPC `tools/call` `params.name` (e.g. legacy `catalog` / `research` /
       `researchdata.*`) in both `instruction` text and structured `additional_context` even
       without any mention of `researchdata` or `:8960/mcp`, while ignoring clean migrated tools.
    4. After matching a structured legacy request dict in `additional_context`, scanner continues
       recursing into child fields (e.g. `fallback` calling `community(route="employee", ...)`)
       and sibling fields in the same task, preserving each finding's field path.
    """
    mig = _load_module(
        "_r7_mig_scan",
        REPO_ROOT / "scripts/dalton/ops/prod/migrate_automation_instructions_b4.py",
    )

    rows = [
        # Item 3a: instruction ONLY contains a JSON-RPC `tools/call` for legacy `catalog`
        _sample_automation_row(
            "auto-rpc-text",
            instruction=(
                "先列出可用工具目录：\n"
                "```json\n"
                '{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "catalog", "arguments": {}}}\n'
                "```\n"
            ),
            additional_context=None,
        ),
        # Item 3b: additional_context ONLY contains structured JSON-RPC `tools/call` for `catalog`
        _sample_automation_row(
            "auto-rpc-ctx",
            instruction="按附加配置发起调用。",
            additional_context={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "catalog", "arguments": {}},
            },
        ),
        # Item 3c: truncated / non-JSON `tools/call` snippet in text
        _sample_automation_row(
            "auto-rpc-truncated",
            instruction='请求模板：{"method": "tools/call", "params": {"name": "catalog", "arguments": {...}}}',
            additional_context=None,
        ),
        # Item 4: parent dict is a structured legacy request AND has child `fallback` + nested `backup`
        _sample_automation_row(
            "auto-nested-ctx",
            instruction="执行附加配置中的请求。",
            additional_context={
                "tool": "research",
                "arguments": {"route": "alphaengine", "query": "NVDA"},
                "fallback": 'community(route="employee", operation="blind", query="NVDA")',
                "backup": {
                    "method": "tools/call",
                    "params": {"name": "catalog", "arguments": {}},
                },
            },
        ),
        # Clean migrated JSON-RPC `tools/call` requests MUST NOT be flagged
        _sample_automation_row(
            "auto-rpc-clean",
            instruction=(
                '{"jsonrpc": "2.0", "id": 1, "method": "tools/call", '
                '"params": {"name": "dalton_estimates.consensus", "arguments": {"ticker": "NVDA"}}}'
            ),
            additional_context={
                "server": "dalton_discord_history",
                "method": "tools/call",
                "params": {
                    "name": "research",
                    "arguments": {"route": "discord-history", "operation": "list_messages"},
                },
            },
        ),
    ]

    plan = mig.plan_migration_from_rows(rows, plan_id="b4-r7-scan")
    assert plan["total_scanned"] == 5
    assert plan["total_flagged"] == 4
    by_id = {r["automation_id"]: r for r in plan["rows"]}
    assert set(by_id.keys()) == {
        "auto-rpc-text",
        "auto-rpc-ctx",
        "auto-rpc-truncated",
        "auto-nested-ctx",
    }

    # Item 3a: instruction JSON-RPC `tools/call` `catalog`
    rpc_text_refs = by_id["auto-rpc-text"]["suspected_references"]
    assert any(
        ref["field"] == "instruction"
        and ref["line"] == 3
        and ref["kind"] == "structured_request"
        and "catalog" in ref["detail"]
        for ref in rpc_text_refs
    ), rpc_text_refs

    # Item 3b: structured additional_context JSON-RPC `tools/call` `catalog`
    rpc_ctx_refs = by_id["auto-rpc-ctx"]["suspected_references"]
    assert any(
        ref["field"] == "additional_context[$]"
        and ref["kind"] == "structured_request"
        and "params.name='catalog'" in ref["detail"]
        for ref in rpc_ctx_refs
    ), rpc_ctx_refs

    # Item 3c: truncated non-JSON `tools/call`
    rpc_trunc_refs = by_id["auto-rpc-truncated"]["suspected_references"]
    assert any(
        ref["field"] == "instruction"
        and ref["kind"] == "structured_request"
        and "catalog" in ref["snippet"]
        for ref in rpc_trunc_refs
    ), rpc_trunc_refs

    # Item 4: parent structured request + child `fallback` + child `backup` ALL listed with exact paths
    nested_refs = by_id["auto-nested-ctx"]["suspected_references"]
    assert any(
        ref["field"] == "additional_context[$]"
        and ref["kind"] == "structured_request"
        and "tool='research'" in ref["detail"]
        for ref in nested_refs
    ), nested_refs
    assert any(
        ref["field"] == "additional_context[$.fallback]"
        and ref["kind"] == "legacy_call"
        and "employee" in ref["snippet"]
        for ref in nested_refs
    ), nested_refs
    assert any(
        ref["field"] == "additional_context[$.backup]"
        and ref["kind"] == "structured_request"
        and "params.name='catalog'" in ref["detail"]
        for ref in nested_refs
    ), nested_refs


@pytest.mark.asyncio
async def test_r8_migrate_automation_rollback_locks_before_reading_interleaved_apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 8 Item 1 (High):
    `--rollback` MUST acquire the exclusive file lock BEFORE reading the archive file so
    that when `--apply` interleaves and merges a new task into the archive before rollback
    obtains the lock, rollback observes the latest post-lock archive and restores ALL tasks.
    """
    from contextlib import asynccontextmanager, contextmanager

    mig = _load_module(
        "_r8_mig_rb_lock_order",
        REPO_ROOT / "scripts/dalton/ops/prod/migrate_automation_instructions_b4.py",
    )

    rows = [
        _sample_automation_row(
            "auto-1",
            user_id="u-1",
            name="Task One",
            instruction='调用 researchdata.finance(route="estimates", ticker="NVDA")',
            additional_context=None,
        ),
        _sample_automation_row(
            "auto-2",
            user_id="u-2",
            name="Task Two",
            instruction='调用 researchdata.macro(route="market-regime", operation="snapshot")',
            additional_context=None,
        ),
    ]
    base_plan = mig.plan_migration_from_rows(rows, plan_id="b4-r8-interleave")
    plan_copy_1 = copy.deepcopy(base_plan)
    plan_copy_2 = copy.deepcopy(base_plan)
    for r in plan_copy_1["rows"]:
        if r["automation_id"] == "auto-1":
            r["decision"] = "apply"
    for r in plan_copy_2["rows"]:
        if r["automation_id"] == "auto-2":
            r["decision"] = "apply"

    archive_dir = tmp_path / "snapshots"
    report_dir = tmp_path / "reports"
    plan1_path = tmp_path / "plan_1.json"
    plan2_path = tmp_path / "plan_2.json"
    plan1_path.write_text(json.dumps(plan_copy_1, ensure_ascii=False), encoding="utf-8")
    plan2_path.write_text(json.dumps(plan_copy_2, ensure_ascii=False), encoding="utf-8")

    fake_db = _FakePgConn(rows)

    class _FakePool:
        async def open(self) -> None:
            return None

        async def close(self) -> None:
            return None

    @asynccontextmanager
    async def _fake_get_db_conn(conn: Any = None):
        yield conn if conn is not None else fake_db

    async def _fake_lock_pref(
        uid: str, *, conn: Any, notify_storage_mode: str | None = "legacy"
    ) -> dict[str, Any]:
        conn.lock_events.append(f"user_preferences:{uid}")
        return {}

    monkeypatch.setattr(mig, "get_or_create_pool", lambda: _FakePool())
    monkeypatch.setattr(mig, "get_db_connection", _fake_get_db_conn)
    monkeypatch.setattr(
        mig,
        "lock_and_fetch_user_preferences_for_snapshot",
        create_autospec(mig.lock_and_fetch_user_preferences_for_snapshot, side_effect=_fake_lock_pref),
    )

    # 1. Apply plan_copy_1 (auto-1 only) -> archive on disk currently contains ONLY auto-1
    rc_apply_1 = await mig._async_main(
        ["--apply", str(plan1_path), "--archive-dir", str(archive_dir)]
    )
    assert rc_apply_1 == 0
    archive_path = archive_dir / f"automation-instructions-b4-archive-{base_plan['plan_id']}.json"
    arch_before = json.loads(archive_path.read_text(encoding="utf-8"))
    assert [r["automation_id"] for r in arch_before["rows"]] == ["auto-1"]

    # 2. Interleave: right as `--rollback` is about to acquire the exclusive lock, another
    #    process/writer finishes `--apply` for plan_copy_2 (merging auto-2 into archive_path
    #    and updating DB) and releases the lock. Track exact order of lock vs archive read.
    import threading

    events: list[str] = []
    real_lock = mig._exclusive_migration_lock
    real_read_text = Path.read_text
    interleave_armed = True
    rollback_tid: int | None = None

    def _tracked_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if (
            rollback_tid is not None
            and threading.get_ident() == rollback_tid
            and self.resolve() == archive_path.resolve()
        ):
            events.append("rollback_archive_read")
        return real_read_text(self, *args, **kwargs)

    @contextmanager
    def _interleaving_lock(lock_dir: Path):
        nonlocal interleave_armed
        is_rb_thread = rollback_tid is not None and threading.get_ident() == rollback_tid
        if is_rb_thread and interleave_armed:
            interleave_armed = False
            # Simulate concurrent `--apply plan_copy_2` committing & merging auto-2 BEFORE
            # `--rollback` acquires the lock. Because `--rollback` has NOT read the archive yet,
            # `events` MUST still be empty here!
            assert events == [], f"Archive was read before lock acquisition: {events}"

            interleave_err: list[BaseException] = []

            def _run_interleaved_apply() -> None:
                try:
                    asyncio.run(
                        mig.apply_migration_plan(
                            plan_copy_2,
                            archive_dir=archive_dir,
                            conn=fake_db,
                        )
                    )
                except BaseException as exc:  # pragma: no cover - surfaced below
                    interleave_err.append(exc)

            t = threading.Thread(target=_run_interleaved_apply)
            t.start()
            t.join(timeout=10.0)
            assert not t.is_alive(), "Interleaved apply thread timed out"
            assert not interleave_err, f"Interleaved apply failed: {interleave_err[0]!r}"
            events.append("interleaved_apply_2_committed")

        with real_lock(lock_dir) as lp:
            if is_rb_thread:
                events.append("rollback_lock_acquired")
            try:
                yield lp
            finally:
                if is_rb_thread:
                    events.append("rollback_lock_released")

    monkeypatch.setattr(mig, "_exclusive_migration_lock", _interleaving_lock)
    monkeypatch.setattr(Path, "read_text", _tracked_read_text)

    rollback_tid = threading.get_ident()
    try:
        rc_rb = await mig._async_main(
            [
                "--rollback",
                "--archive",
                str(archive_path),
                "--report-dir",
                str(report_dir),
            ]
        )
    finally:
        rollback_tid = None

    assert rc_rb == 0
    # Strict execution order: interleaved apply finished -> rollback acquired lock ->
    # rollback read archive -> rollback released lock (NEVER read before lock!)
    assert events == [
        "interleaved_apply_2_committed",
        "rollback_lock_acquired",
        "rollback_archive_read",
        "rollback_lock_released",
    ]
    report_path = report_dir / f"rollback-report-{base_plan['plan_id']}.json"
    rep = json.loads(report_path.read_text(encoding="utf-8"))
    assert rep["total_archived"] == 2
    assert rep["restored_count"] == 2
    assert {r["automation_id"] for r in rep["restored_rows"]} == {"auto-1", "auto-2"}
    assert fake_db.rows["auto-1"]["instruction"] == rows[0]["instruction"]
    assert fake_db.rows["auto-2"]["instruction"] == rows[1]["instruction"]

    # 3. Direct rollback_migration_archive(Path) also locks before reading & defaults lock_dir to archive parent
    events.clear()
    rollback_tid = threading.get_ident()
    try:
        rep_idempotent = await mig.rollback_migration_archive(
            archive_path,
            report_dir=report_dir,
            conn=fake_db,
        )
    finally:
        rollback_tid = None
    assert rep_idempotent["skipped_already_restored_count"] == 2
    assert events == [
        "rollback_lock_acquired",
        "rollback_archive_read",
        "rollback_lock_released",
    ]


@pytest.mark.asyncio
async def test_r8_migrate_automation_merged_archive_rollback_with_plan_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 8 Item 2 (Medium):
    A merged archive produced by applying two copies of the same `plan_id` (confirming A and B
    respectively) recomputes `record_set_sha256` & `archive_sha256` over the full merged record
    set and passes `--rollback --plan-file` integrity validation when verified with:
    1. Contributing plan 1 (confirming A),
    2. Contributing plan 2 (confirming B),
    3. Combined plan (confirming both A and B), or
    4. Both contributing plans passed together (`--plan-file plan1 --plan-file plan2`),
    while still rejecting tampered archives, truncated record sets, and unrelated/modified plans
    before touching the database.
    """
    from contextlib import asynccontextmanager

    mig = _load_module(
        "_r8_mig_merged_plan_rb",
        REPO_ROOT / "scripts/dalton/ops/prod/migrate_automation_instructions_b4.py",
    )

    rows = [
        _sample_automation_row(
            "auto-1",
            user_id="u-1",
            name="Task One",
            instruction='调用 researchdata.finance(route="estimates", ticker="NVDA")',
            additional_context=None,
        ),
        _sample_automation_row(
            "auto-2",
            user_id="u-2",
            name="Task Two",
            instruction='调用 researchdata.macro(route="market-regime", operation="snapshot")',
            additional_context={"note": "orig"},
        ),
    ]
    base_plan = mig.plan_migration_from_rows(rows, plan_id="b4-r8-merged-rb")
    plan_1 = copy.deepcopy(base_plan)
    plan_2 = copy.deepcopy(base_plan)
    plan_12 = copy.deepcopy(base_plan)
    for r in plan_1["rows"]:
        if r["automation_id"] == "auto-1":
            r["decision"] = "apply"
    for r in plan_2["rows"]:
        if r["automation_id"] == "auto-2":
            r["decision"] = "apply"
    for r in plan_12["rows"]:
        r["decision"] = "apply"

    archive_dir = tmp_path / "archives"
    report_dir = tmp_path / "reports"
    plan1_path = tmp_path / "plan_1.json"
    plan2_path = tmp_path / "plan_2.json"
    plan12_path = tmp_path / "plan_12.json"
    plan1_path.write_text(json.dumps(plan_1, ensure_ascii=False), encoding="utf-8")
    plan2_path.write_text(json.dumps(plan_2, ensure_ascii=False), encoding="utf-8")
    plan12_path.write_text(json.dumps(plan_12, ensure_ascii=False), encoding="utf-8")

    # CLI parser: `--apply` rejects multiple plan files; `--rollback` accepts repeated `--plan-file`
    with pytest.raises(SystemExit):
        mig._parse_cli_args(["--apply", str(plan1_path), "--plan-file", str(plan2_path)])
    parsed_rb = mig._parse_cli_args(
        [
            "--rollback",
            "--archive",
            str(tmp_path / "arch.json"),
            "--plan-file",
            str(plan1_path),
            "--plan-file",
            str(plan2_path),
        ]
    )
    assert parsed_rb.plan_file == plan1_path
    assert parsed_rb.plan_files == [plan1_path, plan2_path]

    fake_db = _FakePgConn(rows)

    class _FakePool:
        async def open(self) -> None:
            return None

        async def close(self) -> None:
            return None

    @asynccontextmanager
    async def _fake_get_db_conn(conn: Any = None):
        yield conn if conn is not None else fake_db

    async def _fake_lock_pref(
        uid: str, *, conn: Any, notify_storage_mode: str | None = "legacy"
    ) -> dict[str, Any]:
        conn.lock_events.append(f"user_preferences:{uid}")
        return {}

    monkeypatch.setattr(mig, "get_or_create_pool", lambda: _FakePool())
    monkeypatch.setattr(mig, "get_db_connection", _fake_get_db_conn)
    monkeypatch.setattr(
        mig,
        "lock_and_fetch_user_preferences_for_snapshot",
        create_autospec(mig.lock_and_fetch_user_preferences_for_snapshot, side_effect=_fake_lock_pref),
    )

    # Sequential staged apply: plan_1 (auto-1) then plan_2 (auto-2)
    r1 = await mig.apply_migration_plan(plan_1, archive_dir=archive_dir, conn=fake_db)
    assert r1["updated_automation_ids"] == ["auto-1"]
    arch_path = Path(r1["archive_path"])
    arch_after_1 = json.loads(arch_path.read_text(encoding="utf-8"))
    assert arch_after_1["record_set_sha256"] == mig.compute_record_set_sha256(
        base_plan["plan_id"], arch_after_1["rows"]
    )

    r2 = await mig.apply_migration_plan(plan_2, archive_dir=archive_dir, conn=fake_db)
    assert r2["updated_automation_ids"] == ["auto-2"]
    arch_merged = json.loads(arch_path.read_text(encoding="utf-8"))
    assert [r["automation_id"] for r in arch_merged["rows"]] == ["auto-1", "auto-2"]
    assert arch_merged["merged_plan_sha256s"] == sorted(
        [mig.compute_plan_sha256(plan_1), mig.compute_plan_sha256(plan_2)]
    )
    # record_set_sha256 & archive_sha256 MUST be recomputed over the merged full record set
    assert arch_merged["record_set_sha256"] != arch_after_1["record_set_sha256"]
    assert arch_merged["record_set_sha256"] == mig.compute_record_set_sha256(
        base_plan["plan_id"], arch_merged["rows"]
    )
    assert arch_merged["archive_sha256"] == mig.compute_archive_sha256(arch_merged)

    migrated_rows_snapshot = copy.deepcopy(fake_db.rows)

    def _reset_to_migrated() -> None:
        fake_db.rows = copy.deepcopy(migrated_rows_snapshot)

    # Mode A: `--rollback --archive <merged> --plan-file <plan_1>` passes & restores BOTH
    rc_a = await mig._async_main(
        [
            "--rollback",
            "--archive",
            str(arch_path),
            "--plan-file",
            str(plan1_path),
            "--report-dir",
            str(report_dir),
        ]
    )
    assert rc_a == 0
    rep_a = json.loads((report_dir / f"rollback-report-{base_plan['plan_id']}.json").read_text())
    assert rep_a["restored_count"] == 2
    assert fake_db.rows["auto-1"]["instruction"] == rows[0]["instruction"]
    assert fake_db.rows["auto-2"]["instruction"] == rows[1]["instruction"]

    # Mode B: `--rollback --archive <merged> --plan-file <plan_2>` passes & restores BOTH
    _reset_to_migrated()
    rc_b = await mig._async_main(
        [
            "--rollback",
            "--archive",
            str(arch_path),
            "--plan-file",
            str(plan2_path),
            "--report-dir",
            str(report_dir),
        ]
    )
    assert rc_b == 0
    rep_b = json.loads((report_dir / f"rollback-report-{base_plan['plan_id']}.json").read_text())
    assert rep_b["restored_count"] == 2
    assert fake_db.rows["auto-1"]["instruction"] == rows[0]["instruction"]
    assert fake_db.rows["auto-2"]["instruction"] == rows[1]["instruction"]

    # Mode C: `--rollback --archive <merged> --plan-file <plan_12>` (combined plan) passes & restores BOTH
    _reset_to_migrated()
    rc_c = await mig._async_main(
        [
            "--rollback",
            "--archive",
            str(arch_path),
            "--plan-file",
            str(plan12_path),
            "--report-dir",
            str(report_dir),
        ]
    )
    assert rc_c == 0
    rep_c = json.loads((report_dir / f"rollback-report-{base_plan['plan_id']}.json").read_text())
    assert rep_c["restored_count"] == 2
    assert fake_db.rows["auto-1"]["instruction"] == rows[0]["instruction"]
    assert fake_db.rows["auto-2"]["instruction"] == rows[1]["instruction"]

    # Mode D: `--rollback --archive <merged> --plan-file <plan_1> --plan-file <plan_2>` passes & restores BOTH
    _reset_to_migrated()
    rc_d = await mig._async_main(
        [
            "--rollback",
            "--archive",
            str(arch_path),
            "--plan-file",
            str(plan1_path),
            "--plan-file",
            str(plan2_path),
            "--report-dir",
            str(report_dir),
        ]
    )
    assert rc_d == 0
    rep_d = json.loads((report_dir / f"rollback-report-{base_plan['plan_id']}.json").read_text())
    assert rep_d["restored_count"] == 2
    assert fake_db.rows["auto-1"]["instruction"] == rows[0]["instruction"]
    assert fake_db.rows["auto-2"]["instruction"] == rows[1]["instruction"]

    # Negative checks: MUST reject tampering/mismatches BEFORE touching DB
    db_touched = False

    def _forbid_db(*_a: Any, **_kw: Any):
        nonlocal db_touched
        db_touched = True
        raise AssertionError("DB must NOT be touched when rollback plan/archive verification fails")

    monkeypatch.setattr(mig, "get_db_connection", _forbid_db)

    # N1: Tampered record_set_sha256 (even with recomputed archive_sha256)
    bad_rec_sha = copy.deepcopy(arch_merged)
    bad_rec_sha["record_set_sha256"] = "0" * 64
    bad_rec_sha["archive_sha256"] = mig.compute_archive_sha256(bad_rec_sha)
    with pytest.raises(ValueError, match="record_set_sha256 mismatch"):
        await mig.rollback_migration_archive(bad_rec_sha, expected_plan=plan_12, report_dir=report_dir)
    assert not db_touched

    # N2: Truncated merged archive (dropped auto-1) rejected when verified with plan_1 or plan_12 or [plan_1, plan_2]
    truncated = copy.deepcopy(arch_merged)
    truncated["rows"] = [copy.deepcopy(arch_merged["rows"][1])]
    truncated["record_set_sha256"] = mig.compute_record_set_sha256(
        base_plan["plan_id"], truncated["rows"]
    )
    truncated["archive_sha256"] = mig.compute_archive_sha256(truncated)
    for bad_plan_arg in (plan_1, plan_12, [plan_1, plan_2]):
        with pytest.raises(RuntimeError, match="missing=\\['auto-1'\\]"):
            await mig.rollback_migration_archive(
                truncated, expected_plan=bad_plan_arg, report_dir=report_dir
            )
    assert not db_touched

    # N3: Combined plan with modified target_instruction rejected
    tampered_plan_12 = copy.deepcopy(plan_12)
    tampered_plan_12["rows"][1]["target_instruction"] += " # tampered"
    with pytest.raises(RuntimeError, match="plan_sha256 mismatch"):
        await mig.rollback_migration_archive(
            arch_merged, expected_plan=tampered_plan_12, report_dir=report_dir
        )
    assert not db_touched

    # N4: Unconfirmed base_plan (all pending, not in merged_plan_sha256s) rejected
    with pytest.raises(RuntimeError, match="plan_sha256 mismatch"):
        await mig.rollback_migration_archive(
            arch_merged, expected_plan=base_plan, report_dir=report_dir
        )
    assert not db_touched

    # N5: Different plan_id rejected
    other_plan = copy.deepcopy(plan_12)
    other_plan["plan_id"] = "b4-r8-other-plan"
    with pytest.raises(RuntimeError, match="plan_id mismatch"):
        await mig.rollback_migration_archive(
            arch_merged, expected_plan=other_plan, report_dir=report_dir
        )
    assert not db_touched


@pytest.mark.asyncio
async def test_ai_finance_transport_maps_container_host_to_loopback_on_the_mac(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shared repo .env names `host.docker.internal:8951` for containers; the host-side
    bridge must call loopback, as its other forwarders do (that name resolves through the
    proxy's fake-IP DNS on the Mac and the call gets an empty reply)."""
    import researchdata_bridge as rb

    seen_urls: list[str] = []

    async def _host_handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        body = json.loads(request.content.decode("utf-8"))
        envelope = {
            "ok": True,
            "status": "ok",
            "executed": True,
            "data": {"isError": False, "structuredContent": {"authenticated": True}},
        }
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"content": [{"type": "text", "text": json.dumps(envelope)}], "isError": False},
            },
        )

    real_exists = rb.os.path.exists
    monkeypatch.setattr(
        rb.os.path, "exists", lambda p: False if p == "/.dockerenv" else real_exists(p)
    )
    cfg = rb.BridgeConfig()
    cfg.admin_token = "admin-tok"
    cfg.research_host_url = "http://host.docker.internal:8951"
    cfg.research_host_token = "host-tok"
    bridge = rb.ResearchDataBridge(cfg)
    loop = asyncio.get_running_loop()
    caller = {"user": "u", "workspace": "w", "thread": "t"}
    async with httpx.AsyncClient(transport=httpx.MockTransport(_host_handler)) as fake_http:
        bridge._research_host_http = fake_http
        _set_state_env(monkeypatch, "b4_forwarding")
        transport_fn = rb._ai_finance_transport(bridge, loop, caller)
        with contextlib.suppress(Exception):
            # Only the address matters here; the reply shape is covered by the test above.
            await asyncio.to_thread(transport_fn, "auth_status", {}, 15.0)
    assert seen_urls == ["http://127.0.0.1:8951/mcp/alphaengine"]
