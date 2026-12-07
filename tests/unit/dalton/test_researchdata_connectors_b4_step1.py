"""Unit tests for Batch 4 Step 1 (`docs/dalton/features/researchdata-connectors.md` §6.5 (4)).

Covers all five Step 1 acceptance groups plus Round 2 hardening:
  (a) Unified cutover state gating across sandbox, `:8951`, and `:8960`, conflict fail-closed,
      capability load failure conservative default, Core Discord gate, frontend 1:1 sync
  (b) AlphaEngine exclusive owner lock enforcement on all write paths, standby JSON-only probe,
      concurrent HTTP handoff on `:8951` & `:8960` (direct + `all` fanout), real SQLite
      checkpoint busy, `operation_id`-checked receipt & preserved uncheckpointed WAL recovery,
      and 5-field usage serialization
  (c) Short-observation gating (`boot_id` + counter maps + `draining == False` before timing),
      restart delta + >300s gap deduction, real bridge counters, public stdio source sampling
      (`dalton_sec`, `dalton_macro`), and Guidepoint persisted refresh counters
  (d) `gcal` host internal routes (`/internal/tracker-calendar/*`) cutover & admin isolation,
      `legacy_gws` bidirectional event cleanup (cutover & rollback) with legacy markers/contracts
  (e) Parameterized 3-state forwarding (`b3b_steady`, `b4_forwarding`, rollback) for all 7
      Batch 3b host MCP routes (`sales-mail` -> `federated.sales_mail` incl. TMTB) + both ingest
      routes, Guidepoint non-search `unsupported_operation`, Xueqiu 5-op CLI parity, community
      env filtering & token redaction in responses/logs, single-deadline timeouts & process-group
      reap before inflight=0, `transcript` cache/singleflight/breaker/soft-reminder, `market-regime`
      holiday & weekend A-share T-1 parity, and real `package_release.sh` core package verification
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any
from unittest.mock import create_autospec

from fastapi.testclient import TestClient
import httpx
import pytest

from src.dalton.capabilities import (
    BATCH4_COMMERCIAL_BUNDLED_PLUGINS,
    BATCH4_COMMERCIAL_MCP_SERVERS,
    CAPABILITY_SPECS,
    CapabilityId,
    ConnectorCutoverState,
    find_capability_env_conflicts,
    is_bundled_plugin_enabled_by_capability,
    is_mcp_server_enabled_by_capability,
    resolve_connector_cutover_state,
)
from src.dalton.data_map import health as data_map_health_mod
from src.dalton.integrations import tracker_calendar as tracker_cal_mod
from src.dalton.profile import DeploymentProfile
from src.dalton.research_host.app import ResearchHostConfig, create_app
from src.dalton.research_host.auth import CURRENT_CALLER_HEADERS

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DALTON_DIR = REPO_ROOT / "scripts" / "dalton"
RESEARCH_RUNTIME_DIR = SCRIPTS_DALTON_DIR / "research_runtime"
OPS_PROD_DIR = SCRIPTS_DALTON_DIR / "ops" / "prod"
OPS_DIR = SCRIPTS_DALTON_DIR / "ops"

for _p in (str(SCRIPTS_DALTON_DIR), str(RESEARCH_RUNTIME_DIR), str(OPS_PROD_DIR), str(OPS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import alphaengine_lock as ae_lock_mod  # noqa: E402
import alphaengine_search_cache as ae_cache_mod  # noqa: E402
import check_core_release_package as core_pkg_check_mod  # noqa: E402
import export_ops_status as ops_status_mod  # noqa: E402
from host_connectors.alphaengine import AlphaEngineConnector  # noqa: E402
from host_connectors.cnhk import CnHkConnector  # noqa: E402
from host_connectors.community import CommunityConnector  # noqa: E402
from host_connectors.estimates import EstimatesConnector  # noqa: E402
from host_connectors.guidepoint import GuidepointConnector, GuidepointTokenManager  # noqa: E402
from host_connectors.market_regime import MarketRegimeConnector  # noqa: E402
from host_connectors.office import OfficeConnector  # noqa: E402
import researchdata_bridge as bridge_mod  # noqa: E402


def _clean_env(monkeypatch: pytest.MonkeyPatch, *, app_env: str = "dalton") -> None:
    for key in list(os.environ.keys()):
        if key.startswith("DALTON_CAP_") or key in (
            "APP_ENV",
            "DALTON_PROFILE",
            "DALTON_ENABLED",
            "DALTON_HOST_PLATFORM",
            "DALTON_BATCH3_CONNECTORS_ENABLED",
            "DALTON_BATCH4_CONNECTORS_ENABLED",
            "DALTON_BRIDGE_MCP_MODE",
            "DALTON_DISCORD_BRIDGE_MCP_URL",
            "DALTON_DISCORD_HISTORY_MCP_URL",
            "DALTON_DISCORD_HISTORY_MCP_TOKEN",
            "DALTON_RESEARCH_HOST_URL",
            "DALTON_RESEARCH_HOST_TOKEN",
            "DALTON_RESEARCH_ADMIN_TOKEN",
            "DALTON_BRIDGE_URL",
            "DALTON_BRIDGE_ADMIN_TOKEN",
            "DALTON_ALPHAENGINE_OWNERSHIP_FILE",
            "DALTON_GUIDEPOINT_OWNERSHIP_FILE",
            "DALTON_OPS_CONTROLLED_PROBE",
            "DALTON_PUBLIC_STDIO_METRICS_FILE",
            "CHANNEL_GATEWAY_URL",
            "DALTON_GCAL_CALENDAR_ID",
            "DALTON_GCAL_BACKEND",
            "DALTON_RESEARCH_HOST_EXTRA_MODULES",
            "DALTON_RESEARCH_HOST_EXTRA_PYTHONPATH",
        ):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("APP_ENV", app_env)
    if app_env == "core":
        monkeypatch.setenv("DALTON_PROFILE", "core")
    else:
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        monkeypatch.setenv("DALTON_ENABLED", "true")
    monkeypatch.setenv("DALTON_HOST_PLATFORM", "macos")


def _make_bridge(tmp_path: Path) -> bridge_mod.ResearchDataBridge:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    usage_file = tmp_path / "bridge-usage.json"
    cfg = bridge_mod.BridgeConfig()
    cfg.token = "mcp-tok-test"
    cfg.admin_token = "admin-tok-test"
    cfg.cache_dir = cache_dir
    cfg.alphaengine_cache_db = cache_dir / "alphaengine_search_cache.sqlite3"
    cfg.usage_file = usage_file
    cfg.alphaengine_usage_file = log_dir / "alphaengine_usage.jsonl"
    cfg.alphaengine_query_log_dir = log_dir / "alphaengine_search_queries"
    return bridge_mod.ResearchDataBridge(cfg)


def _make_httpx_async_client_double(post_side_effect: Any) -> Any:
    """Build a `create_autospec(httpx.AsyncClient)` double configuring autospec methods directly."""
    client = create_autospec(httpx.AsyncClient, instance=True)
    client.__aenter__.return_value = client
    client.__aexit__.return_value = None
    client.post.side_effect = post_side_effect
    return client


def _make_httpx_response_double(status_code: int, payload: dict[str, Any]) -> Any:
    resp = create_autospec(httpx.Response, instance=True)
    resp.status_code = status_code
    resp.headers = httpx.Headers({"content-type": "application/json", "mcp-session-id": "sess-1"})
    resp.text = json.dumps(payload, ensure_ascii=False)
    resp.json.return_value = payload
    resp.raise_for_status.return_value = None
    return resp


def _make_host_app(
    tmp_path: Path,
    *,
    mcp_token: str = "host-mcp-secret",
    admin_token: str = "host-admin-secret",
    environ: dict[str, str] | None = None,
) -> Any:
    cfg = ResearchHostConfig(
        data_root=tmp_path / "data",
        mcp_token=mcp_token,
        admin_token=admin_token,
        profile=DeploymentProfile.EVERFLOW,
        extra_modules=["host_connectors"],
        extra_python_paths=[str(RESEARCH_RUNTIME_DIR)],
        environ=dict(os.environ) if environ is None else dict(environ),
    )
    return create_app(cfg)


# ---------------------------------------------------------------------------
# (a) Unified Cutover Gating, Conflict Fail-Closed, Cap Load Failure, Core Sync
# ---------------------------------------------------------------------------


def test_group_a_cutover_state_machine_and_fail_closed_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")

    # Default Everflow state = b3b_steady: Batch 4 commercial connectors NOT mounted in production,
    # and `dalton_discord_history` defaults OFF until `DALTON_DISCORD_HISTORY_MCP_URL` is explicitly set.
    assert resolve_connector_cutover_state() == ConnectorCutoverState.B3B_STEADY
    assert is_mcp_server_enabled_by_capability("researchdata") is True
    assert is_bundled_plugin_enabled_by_capability("dalton-data") is True
    for srv in BATCH4_COMMERCIAL_MCP_SERVERS:
        assert is_mcp_server_enabled_by_capability(srv) is False
    for plg in BATCH4_COMMERCIAL_BUNDLED_PLUGINS:
        assert is_bundled_plugin_enabled_by_capability(plg) is False
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is False
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is False
    # Explicitly setting DALTON_DISCORD_HISTORY_MCP_URL mounts it in b3b_steady (decoupled from cutover_state)
    monkeypatch.setenv(
        "DALTON_DISCORD_HISTORY_MCP_URL", "http://host.docker.internal:8962/mcp/discord-history"
    )
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is True
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is True
    # Explicitly setting DALTON_DISCORD_HISTORY_MCP_URL="" disables it again
    monkeypatch.setenv("DALTON_DISCORD_HISTORY_MCP_URL", "")
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is False
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is False
    monkeypatch.delenv("DALTON_DISCORD_HISTORY_MCP_URL", raising=False)

    # b4_forwarding: Batch 4 mounted, legacy researchdata/dalton-data unmounted
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
    monkeypatch.setenv(
        "DALTON_DISCORD_HISTORY_MCP_URL", "http://host.docker.internal:8962/mcp/discord-history"
    )
    assert resolve_connector_cutover_state() == ConnectorCutoverState.B4_FORWARDING
    assert is_mcp_server_enabled_by_capability("researchdata") is False
    assert is_bundled_plugin_enabled_by_capability("dalton-data") is False
    for srv in BATCH4_COMMERCIAL_MCP_SERVERS:
        assert is_mcp_server_enabled_by_capability(srv) is True
    for plg in BATCH4_COMMERCIAL_BUNDLED_PLUGINS:
        assert is_bundled_plugin_enabled_by_capability(plg) is True
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is True
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is True

    # b4_discord_only: same mounting as b4_forwarding
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "discord_only")
    assert resolve_connector_cutover_state() == ConnectorCutoverState.B4_DISCORD_ONLY
    assert is_mcp_server_enabled_by_capability("researchdata") is False
    assert is_mcp_server_enabled_by_capability("dalton_alphaengine") is True
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is True

    # cutover_mode_conflict #1: BATCH4=true + MODE=full -> fail-closed for research bridge / host servers,
    # while channel-gateway `dalton_discord_history` stays unaffected by research cutover conflict.
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "full")
    assert resolve_connector_cutover_state() == ConnectorCutoverState.CUTOVER_MODE_CONFLICT
    conflicts = find_capability_env_conflicts()
    assert any(c.get("reason") == "cutover_mode_conflict" for c in conflicts)
    assert is_mcp_server_enabled_by_capability("researchdata") is False
    assert is_bundled_plugin_enabled_by_capability("dalton-data") is False
    for srv in (*BATCH4_COMMERCIAL_MCP_SERVERS, "dalton_company_wiki", "dalton_guidepoint"):
        assert is_mcp_server_enabled_by_capability(srv) is False
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is True
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is True

    # cutover_mode_conflict #2: BATCH4=false + MODE=forward_migrated -> fail-closed
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "false")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
    assert resolve_connector_cutover_state() == ConnectorCutoverState.CUTOVER_MODE_CONFLICT
    conflicts2 = find_capability_env_conflicts()
    assert any(c.get("reason") == "cutover_mode_conflict" for c in conflicts2)
    assert is_mcp_server_enabled_by_capability("researchdata") is False
    assert is_mcp_server_enabled_by_capability("dalton_office") is False


@pytest.mark.asyncio
async def test_item1_unified_cutover_gating_on_research_host_and_legacy_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", "host-mcp-secret")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "host-admin-secret")
    monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(tmp_path / "handoff-journal.json"))
    monkeypatch.setenv("DALTON_GUIDEPOINT_OWNERSHIP_FILE", str(tmp_path / "handoff-journal.json"))

    # 1. b3b_steady on :8951: ONLY standby AlphaEngine probe & legacy federated proxy;
    #    six new Batch 4 MCP routes + 2 tracker-calendar internal routes NOT registered & refused.
    app_steady = _make_host_app(tmp_path)
    client_steady = TestClient(app_steady)
    hz = client_steady.get("/healthz").json()
    assert hz["ok"] is True
    assert hz["cutover_state"] == "b3b_steady"
    assert "probes" not in hz and "connectors" not in hz
    adm_hz = client_steady.get(
        "/admin/health",
        headers={"Authorization": "Bearer host-admin-secret"},
    ).json()
    assert "alphaengine" in adm_hz["probes"]
    assert adm_hz["probes"]["alphaengine"]["standby"] is True
    assert adm_hz["probes"]["alphaengine"]["owner_lock_held"] is False
    assert "federated" in adm_hz["connectors"]
    for b4_route in ("alphaengine", "office", "estimates", "cnhk", "market-regime", "community"):
        assert b4_route not in adm_hz["connectors"]
        resp = client_steady.post(
            f"/mcp/{b4_route}",
            headers={"Authorization": "Bearer host-mcp-secret"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert resp.status_code == 403
        assert resp.json()["error_code"] == "cutover_route_disabled"
    resp_cal = client_steady.get(
        "/internal/tracker-calendar/runtime-info",
        headers={"Authorization": "Bearer host-admin-secret"},
    )
    assert resp_cal.status_code == 403
    assert resp_cal.json()["error_code"] == "cutover_route_disabled"

    # 2. conflict on :8951: ALL old & new MCP, ingest, internal routes explicitly refused with 503
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "full")
    app_conflict = _make_host_app(tmp_path)
    client_conflict = TestClient(app_conflict)
    hz_c = client_conflict.get("/healthz").json()
    assert hz_c["ok"] is False
    assert hz_c["status"] == "cutover_mode_conflict"
    for route in ("company-wiki", "alphaengine", "federated"):
        rc = client_conflict.post(
            f"/mcp/{route}",
            headers={"Authorization": "Bearer host-mcp-secret"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert rc.status_code == 503
        assert rc.json()["error_code"] == "cutover_mode_conflict"
    ri = client_conflict.post(
        "/ingest/wiki",
        headers={"Authorization": "Bearer host-admin-secret"},
        json={"title": "x"},
    )
    assert ri.status_code == 503
    assert ri.json()["error_code"] == "cutover_mode_conflict"

    # 3. conflict on :8960: refuses all old & new routes without entering normal dispatch
    bridge = _make_bridge(tmp_path)
    assert bridge._bridge_mcp_mode() == "conflict"
    assert await bridge.get_filtered_tools() == []
    for tool_name, args in (
        ("research", {"route": "alphaengine", "query": "NVDA"}),
        ("research", {"route": "discord-history", "channel_id": "123"}),
        ("research", {"route": "company-wiki", "query": "NVDA"}),
    ):
        reply = await bridge.handle_tools_call(1, {"name": tool_name, "arguments": args})
        sc = reply["result"]["structuredContent"]
        assert reply["result"]["isError"] is True
        assert sc["error_code"] == "cutover_mode_conflict"
    c_w, p_w = await bridge.handle_wiki_ingest({"title": "Note"})
    assert c_w == 503 and p_w["error_code"] == "cutover_mode_conflict"
    c_s, p_s = await bridge.handle_sales_notes_ingest({"title": "Note"})
    assert c_s == 503 and p_s["error_code"] == "cutover_mode_conflict"

    # 4. Capability module load failure on :8960 -> conservative fail-closed ("conflict"), never infers mode
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "false")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "full")
    monkeypatch.setitem(sys.modules, "src.dalton.capabilities", None)
    with caplog.at_level(logging.ERROR):
        assert bridge._bridge_mcp_mode() == "conflict"
    assert "cutover" in caplog.text.lower() or "capabilities" in caplog.text.lower()


def test_group_a_core_discord_history_three_cases_and_alphaengine_decoupled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="core")
    assert resolve_connector_cutover_state() == ConnectorCutoverState.CORE_SPLIT_PUBLIC
    assert CAPABILITY_SPECS[CapabilityId.ALPHAENGINE].depends_on == ()

    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "true")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "true")

    # Core default URL is empty -> disabled even when CHANNEL_DISCORD is enabled
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is False
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is False

    # Legacy DALTON_DISCORD_BRIDGE_MCP_URL is ignored (no fallback)
    monkeypatch.setenv("DALTON_DISCORD_BRIDGE_MCP_URL", "http://discord-bridge:8960/mcp")
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is False
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is False

    # Valid DALTON_DISCORD_HISTORY_MCP_URL + CHANNEL_DISCORD -> enabled in Core
    monkeypatch.setenv(
        "DALTON_DISCORD_HISTORY_MCP_URL", "http://channel-gateway:8962/mcp/discord-history"
    )
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is True
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is True

    # Explicit empty or non-HTTP(S) URL -> disabled
    monkeypatch.setenv("DALTON_DISCORD_HISTORY_MCP_URL", "")
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is False
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is False
    monkeypatch.setenv("DALTON_DISCORD_HISTORY_MCP_URL", "ftp://bad-scheme/mcp/discord-history")
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is False

    # CHANNEL_DISCORD disabled -> disabled even with valid URL
    monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "false")
    monkeypatch.setenv(
        "DALTON_DISCORD_HISTORY_MCP_URL", "https://gateway.example.com/mcp/discord-history"
    )
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is False
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is False


def test_group_a_frontend_capability_enum_1_to_1_sync() -> None:
    ts_path = REPO_ROOT / "web" / "src" / "hooks" / "useCapabilities.ts"
    text = ts_path.read_text(encoding="utf-8")

    ids_match = re.search(r"export const CAPABILITY_IDS\s*=\s*\[(.*?)\]\s*as const;", text, re.S)
    assert ids_match is not None, "CAPABILITY_IDS not found in useCapabilities.ts"
    fe_ids = set(re.findall(r"'([a-z0-9_]+)'", ids_match.group(1)))
    be_ids = {cap.value for cap in CapabilityId}
    assert fe_ids == be_ids, f"Frontend/Backend CapabilityId mismatch: diff={fe_ids ^ be_ids}"

    defaults_match = re.search(
        r"export const EVERFLOW_DEFAULT_CAPABILITIES:\s*readonly CapabilityId\[\]\s*=\s*\[(.*?)\];",
        text,
        re.S,
    )
    assert defaults_match is not None
    fe_everflow_defaults = set(re.findall(r"'([a-z0-9_]+)'", defaults_match.group(1)))
    assert "problem_reports" not in fe_everflow_defaults
    assert {"estimates", "cn_hk", "community_sources"}.issubset(fe_everflow_defaults)


# ---------------------------------------------------------------------------
# (b) AlphaEngine Lock Enforcement, Standby JSON-Only, Concurrent HTTP Handoff,
#     Real SQLite Checkpoint Busy, Operation-ID Receipt & Uncheckpointed WAL
# ---------------------------------------------------------------------------


def test_group_b_alphaengine_concurrent_usage_serialization_and_recovery(tmp_path: Path) -> None:
    ts_day1 = datetime(2026, 11, 28, 23, 59, 0, tzinfo=timezone.utc).timestamp()
    ts_day2 = datetime(2026, 11, 29, 0, 1, 0, tzinfo=timezone.utc).timestamp()
    now_ref = [ts_day1]
    db_path = tmp_path / "alphaengine_search_cache.sqlite3"
    usage_file = tmp_path / "bridge-usage.json"

    usage_file.write_text(
        json.dumps(
            {
                "2026-11-28": {
                    "calls": 3,
                    "first_open_calls": 3,
                    "repeat_calls": 1,
                    "total_calls": 4,
                    "chars": 1500,
                }
            }
        ),
        encoding="utf-8",
    )
    lock_held = [True]
    cache = ae_cache_mod.AlphaEngineSearchCache(
        db_path, now_fn=lambda: now_ref[0], lock_check_fn=lambda: lock_held[0]
    )
    startup = cache.sync_usage_ledger_on_startup_sync(usage_file)
    assert startup["ok"] is True

    # Lock-not-held write path MUST raise RuntimeError
    lock_held[0] = False
    with pytest.raises(RuntimeError, match="owner lock not held"):
        cache.record_doc_read_and_publish_sync("doc-forbidden", 10, usage_file)
    lock_held[0] = True

    tasks = [(f"doc-unique-{i}", 100 + i) for i in range(12)] + [
        ("doc-unique-0", 50),
        ("doc-unique-1", 60),
        ("doc-unique-2", 70),
    ]
    observed_seqs: list[int] = []

    def _on_commit(seq: int, _snap: dict[str, int]) -> None:
        observed_seqs.append(seq)

    def _worker(item: tuple[str, int]) -> tuple[bool, dict[str, int]]:
        doc_id, chars = item
        return cache.record_doc_read_and_publish_sync(
            doc_id, chars, usage_file, _on_after_sqlite_commit=_on_commit
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_worker, tasks))

    assert len(results) == len(tasks)
    assert observed_seqs == sorted(observed_seqs)
    assert len(set(observed_seqs)) == len(tasks)

    sql_today = cache.read_daily_usage_today_sync()
    json_today = json.loads(usage_file.read_text(encoding="utf-8"))["2026-11-28"]
    for field in ("calls", "first_open_calls", "repeat_calls", "total_calls", "chars"):
        assert sql_today[field] == json_today[field]
    assert sql_today["calls"] == 15
    assert sql_today["repeat_calls"] == 4
    assert sql_today["total_calls"] == 19
    assert sql_today["chars"] == 1500 + sum(c for _, c in tasks)

    usage_file.unlink()
    rebuild = cache.sync_usage_ledger_on_startup_sync(usage_file)
    assert rebuild["ok"] is True
    rebuilt_json = json.loads(usage_file.read_text(encoding="utf-8"))["2026-11-28"]
    for field in ("calls", "first_open_calls", "repeat_calls", "total_calls", "chars"):
        assert rebuilt_json[field] == sql_today[field]

    now_ref[0] = ts_day2
    next_first_open, _ = cache.record_doc_read_and_publish_sync("doc-next-day", 321, usage_file)
    assert next_first_open is True
    all_days = json.loads(usage_file.read_text(encoding="utf-8"))
    assert all_days["2026-11-28"]["calls"] == 15
    assert all_days["2026-11-29"]["calls"] == 1
    assert all_days["2026-11-29"]["chars"] == 321


@pytest.mark.asyncio
async def test_group_b_lock_enforcement_standby_json_only_and_real_sqlite_busy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    ownership_file = tmp_path / "handoff-journal.json"
    monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(ownership_file))

    # 1. Standby probe reads ONLY atomic JSON: when today's entry is absent, returns not_ready
    #    and NEVER opens or creates the SQLite file!
    standby_db = tmp_path / "never_opened_standby.sqlite3"
    standby_usage = tmp_path / "standby_usage.json"
    standby_usage.write_text(json.dumps({"2020-01-01": {"calls": 9}}), encoding="utf-8")
    ae_standby = AlphaEngineConnector(
        cache_db=standby_db,
        usage_file=standby_usage,
        alphaengine_usage_file=tmp_path / "ae_usage.jsonl",
        query_log_dir=tmp_path / "qlogs",
        ownership_file=ownership_file,
    )
    ae_standby.initialize_from_ownership()
    assert ae_standby.standby is True
    assert ae_standby.lock_held is False
    h_standby = ae_standby.health()
    assert h_standby["usage_today"]["ready"] is False
    assert h_standby["usage_today"]["status"] == "not_ready"
    assert not standby_db.exists(), "Standby probe must NEVER open SQLite!"

    # prepare-handoff without holding lock MUST return 409 lock_not_acquired without writing receipt
    c_nolock, p_nolock = await ae_standby.handle_prepare_handoff("POST", {"operation_id": "op-no-lock"})
    assert c_nolock == 409
    assert p_nolock["error_code"] == "lock_not_acquired"
    assert not ae_lock_mod.resolve_alphaengine_receipt_file(standby_db).exists()

    # 2. Legacy bridge lock acquire failure:
    #    - In pre-cutover `b3b_steady`, degrades cache to bypass (no standby) while prepare-handoff stays 409.
    #    - In Batch 4 observation state (`b4_forwarding`), fails closed into standby (`_alphaengine_standby=True`).
    bridge_a = _make_bridge(tmp_path)
    bridge_a.initialize_alphaengine_on_startup()
    assert bridge_a._alphaengine_lock_held() is True
    assert bridge_a._alphaengine_standby is False

    bridge_b_steady = _make_bridge(tmp_path)
    steady_res = bridge_b_steady.initialize_alphaengine_on_startup()
    assert steady_res["ok"] is True
    assert steady_res["standby"] is False
    assert steady_res["cache_bypass"] is True
    assert bridge_b_steady._alphaengine_standby is False
    assert bridge_b_steady._alphaengine_lock_held() is False
    # Calling prepare-handoff on unowned bridge STILL returns 409 lock_not_acquired
    cb_code, cb_pay = await bridge_b_steady.handle_alphaengine_prepare_handoff("POST", {"operation_id": "op-b"})
    assert cb_code == 409 and cb_pay["error_code"] == "lock_not_acquired"

    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
    try:
        bridge_b = _make_bridge(tmp_path)
        with pytest.raises(ae_lock_mod.AlphaEngineLockBusyError):
            bridge_b.initialize_alphaengine_on_startup()
        assert bridge_b._alphaengine_standby is True
        assert bridge_b._alphaengine_lock_held() is False
        cb_code2, cb_pay2 = await bridge_b.handle_alphaengine_prepare_handoff("POST", {"operation_id": "op-b2"})
        assert cb_code2 == 409 and cb_pay2["error_code"] == "lock_not_acquired"
    finally:
        monkeypatch.delenv("DALTON_BATCH4_CONNECTORS_ENABLED", raising=False)
        monkeypatch.delenv("DALTON_BRIDGE_MCP_MODE", raising=False)

    # 3. Real SQLite checkpoint busy via an active WAL read snapshot held across a new write!
    bridge_cache = bridge_a._alphaengine_cache
    assert bridge_cache is not None
    bridge_cache.record_doc_read_and_publish_sync("doc-busy-1", 100, bridge_a.cfg.usage_file)
    reader_conn = sqlite3.connect(str(bridge_a.cfg.alphaengine_cache_db), isolation_level=None, timeout=1.0)
    try:
        reader_conn.execute("BEGIN")
        reader_conn.execute("SELECT COUNT(*) FROM ae_daily_usage").fetchone()
        # Write a newer WAL frame while reader_conn pins the older WAL snapshot
        bridge_cache.record_doc_read_and_publish_sync("doc-busy-2", 200, bridge_a.cfg.usage_file)
        # With an open reader pinning an older WAL snapshot, TRUNCATE checkpoint MUST report busy == 1 -> 409!
        c_busy, p_busy = await bridge_a.handle_alphaengine_prepare_handoff(
            "POST", {"operation_id": "op-sqlite-busy", "timeout_s": 1.0}
        )
        assert c_busy == 409
        assert p_busy["error_code"] == "wal_checkpoint_busy"
        assert p_busy["wal_checkpoint_busy"] >= 1
        assert p_busy["handoff_ready"] is False
    finally:
        reader_conn.execute("ROLLBACK")
        reader_conn.close()

    # After reader closes, retry prepare-handoff succeeds with wal_checkpoint_busy == 0
    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_RESEARCH_HOST,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-clean-1"},
    )
    c_ok, p_ok = await bridge_a.handle_alphaengine_prepare_handoff(
        "POST", {"operation_id": "op-clean-1", "timeout_s": 5.0}
    )
    assert c_ok == 200
    assert p_ok["handoff_ready"] is True
    assert p_ok["wal_checkpoint_busy"] == 0
    bridge_a.release_alphaengine_owner_lock()

    # 4. Preserved uncheckpointed WAL + mismatched receipt operation_id -> forces WAL recovery
    raw_writer = sqlite3.connect(str(bridge_a.cfg.alphaengine_cache_db), timeout=2.0)
    try:
        raw_writer.execute("PRAGMA journal_mode=WAL")
        raw_writer.execute("PRAGMA wal_autocheckpoint=0")
        raw_writer.execute(
            """
            INSERT OR REPLACE INTO ae_daily_usage
            (utc_date, seq, calls, first_open_calls, repeat_calls, total_calls, chars, baseline_imported, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("2099-12-31", 7, 42, 40, 2, 44, 9876, 1, time.time()),
        )
        raw_writer.commit()
    finally:
        raw_writer.close()

    # Write stale receipt whose operation_id does NOT match journal's current operation_id ("op-new-2")
    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_RESEARCH_HOST,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-new-2"},
    )
    receipt_path = ae_lock_mod.resolve_alphaengine_receipt_file(bridge_a.cfg.alphaengine_cache_db)
    receipt_path.write_text(
        json.dumps(
            {
                "operation_id": "op-stale-old",
                "sealed": True,
                "wal_checkpoint_busy": 0,
            }
        ),
        encoding="utf-8",
    )

    ae_recover = AlphaEngineConnector(
        cache_db=bridge_a.cfg.alphaengine_cache_db,
        usage_file=bridge_a.cfg.usage_file,
        alphaengine_usage_file=bridge_a.cfg.alphaengine_usage_file,
        query_log_dir=bridge_a.cfg.alphaengine_query_log_dir,
        ownership_file=ownership_file,
    )
    ae_recover.initialize_from_ownership()
    try:
        assert ae_recover.lock_held is True
        assert ae_recover.standby is False
        assert ae_recover._recovery_failed is False
        # Verify uncheckpointed WAL row survived recovery intact!
        verify_conn = sqlite3.connect(str(bridge_a.cfg.alphaengine_cache_db), timeout=2.0)
        try:
            row = verify_conn.execute(
                "SELECT calls, chars FROM ae_daily_usage WHERE utc_date = ?",
                ("2099-12-31",),
            ).fetchone()
        finally:
            verify_conn.close()
        assert row == (42, 9876)
    finally:
        ae_recover.release_owner_lock()

    # 5. Failed WAL recovery (quick_check/checkpoint failure) keeps service unavailable & alerts
    ae_bad = AlphaEngineConnector(
        cache_db=bridge_a.cfg.alphaengine_cache_db,
        usage_file=bridge_a.cfg.usage_file,
        alphaengine_usage_file=bridge_a.cfg.alphaengine_usage_file,
        query_log_dir=bridge_a.cfg.alphaengine_query_log_dir,
        ownership_file=ownership_file,
    )
    wal_fail_stub = create_autospec(ae_bad.cache.wal_recover_and_check_sync)
    wal_fail_stub.return_value = {"ok": False, "quick_check": "corrupt", "wal_checkpoint_busy": 1}
    monkeypatch.setattr(ae_bad.cache, "wal_recover_and_check_sync", wal_fail_stub)
    with caplog.at_level(logging.ERROR):
        with pytest.raises(RuntimeError):
            ae_bad.initialize_from_ownership()
    assert ae_bad.standby is True
    assert ae_bad._recovery_failed is True
    assert "ALERT" in caplog.text
    refused = await ae_bad.call_tool("search_library", {"query": "NVDA"}, active_caps=frozenset({CapabilityId.ALPHAENGINE}))
    assert refused["ok"] is False
    assert refused["error_code"] == "wal_recovery_failed"


@pytest.mark.asyncio
async def test_group_b_concurrent_http_handoff_both_sides_and_all_fanout_inflight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    ownership_file = tmp_path / "handoff-journal.json"
    monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(ownership_file))
    monkeypatch.setenv("DALTON_GUIDEPOINT_OWNERSHIP_FILE", str(ownership_file))

    # 1. Legacy bridge (:8960): concurrent in-flight `all` fanout + `POST /admin/alphaengine/prepare-handoff`
    bridge = _make_bridge(tmp_path)
    bridge.initialize_alphaengine_on_startup()
    entered_fanout = asyncio.Event()
    release_fanout = asyncio.Event()

    async def _slow_ae_cached(*_a: Any, **_kw: Any) -> dict[str, Any]:
        entered_fanout.set()
        await release_fanout.wait()
        return {
            "ok": True,
            "payload": {"ok": True, "results": [{"doc_id": "ae_fan_1", "title": "NVDA Note"}], "returned": 1},
            "upstream_called": True,
            "bridge_cache": {"status": "miss"},
            "error_category": None,
        }

    cached_double = create_autospec(bridge._execute_alphaengine_cached_search)
    cached_double.side_effect = _slow_ae_cached
    monkeypatch.setattr(bridge, "_execute_alphaengine_cached_search", cached_double)

    fanout_task = asyncio.create_task(
        bridge._run_alphaengine_fanout("req-fan-1", {"query": "NVDA", "limit": 3}, 10.0)
    )
    await asyncio.wait_for(entered_fanout.wait(), timeout=2.0)
    assert bridge._alphaengine_inflight == 1

    handoff_task = asyncio.create_task(
        bridge.handle_alphaengine_prepare_handoff("POST", {"operation_id": "op-fan", "timeout_s": 5.0})
    )
    await asyncio.sleep(0.05)
    assert not handoff_task.done(), "prepare-handoff must wait while all-fanout is in-flight"
    # New direct AlphaEngine request during draining must be rejected with service_draining
    drain_reply = await bridge.handle_tools_call(
        99,
        {"name": "research", "arguments": {"route": "alphaengine", "operation": "search_library", "query": "NVDA"}},
    )
    assert drain_reply["result"]["isError"] is True
    assert drain_reply["result"]["structuredContent"]["error_code"] == "service_draining"

    release_fanout.set()
    fanout_res = await fanout_task
    assert fanout_res["ok"] is True
    assert bridge._alphaengine_inflight == 0
    h_code, h_pay = await handoff_task
    assert h_code == 200
    assert h_pay["handoff_ready"] is True
    assert h_pay["wal_checkpoint_busy"] == 0
    bridge.release_alphaengine_owner_lock()

    # 2. Research host (:8951) via real ASGI HTTP entry: concurrent `/mcp/alphaengine` + `/admin/alphaengine/prepare-handoff`
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", "host-mcp-secret")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "host-admin-secret")
    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_RESEARCH_HOST,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-host-http-1"},
    )
    app = _make_host_app(tmp_path)
    ae_conn: AlphaEngineConnector = app.state.runtime.registry.connectors["alphaengine"]
    entered_host_ae = asyncio.Event()
    release_host_ae = asyncio.Event()

    async def _slow_host_post(_url: str, **kwargs: Any) -> Any:
        body = kwargs.get("json") or {}
        req_id = body.get("id", 1)
        if body.get("method") == "initialize":
            return _make_httpx_response_double(200, {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2024-11-05"}})
        entered_host_ae.set()
        await release_host_ae.wait()
        sc = {"metadata": {"doc_id": "ae_http_1"}, "text": "body text", "returned_chars": 9}
        return _make_httpx_response_double(
            200,
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps(sc)}], "structuredContent": sc, "isError": False},
            },
        )

    ae_conn._http_client_factory = lambda **_kw: _make_httpx_async_client_double(_slow_host_post)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        req_task = asyncio.create_task(
            http.post(
                "/mcp/alphaengine",
                headers={"Authorization": "Bearer host-mcp-secret"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "get_document", "arguments": {"doc_id": "ae_http_1"}},
                },
            )
        )
        await asyncio.wait_for(entered_host_ae.wait(), timeout=2.0)
        assert ae_conn._inflight == 1
        ho_task = asyncio.create_task(
            http.post(
                "/admin/alphaengine/prepare-handoff",
                headers={"Authorization": "Bearer host-admin-secret"},
                json={"operation_id": "op-host-http-2", "timeout_s": 5.0},
            )
        )
        await asyncio.sleep(0.05)
        assert not ho_task.done(), "host prepare-handoff must wait for in-flight HTTP MCP request"
        release_host_ae.set()
        r_mcp = await req_task
        assert r_mcp.status_code == 200
        r_ho = await ho_task
        assert r_ho.status_code == 200
        ho_body = r_ho.json()
        assert ho_body["handoff_ready"] is True
        assert ho_body["wal_checkpoint_busy"] == 0
    ae_conn.release_owner_lock()


# ---------------------------------------------------------------------------
# (c) Guidepoint Refresh Persistence & Short-Observation Gating / Public Stdio
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_group_c_guidepoint_persisted_refresh_metrics(tmp_path: Path) -> None:
    token_file = tmp_path / "guidepoint_tokens.json"
    token_file.write_text(
        json.dumps({"access_token": "old-tok", "refresh_token": "ref-tok-1", "expires_at": int(time.time()) - 60}),
        encoding="utf-8",
    )
    ownership_file = tmp_path / "handoff-journal.json"
    ownership_file.write_text(json.dumps({"target_owner": "research_host_8951"}), encoding="utf-8")

    async def _post_oauth(*_args: Any, **_kwargs: Any) -> Any:
        return _make_httpx_response_double(
            200, {"access_token": "new-tok-1", "refresh_token": "ref-tok-2", "expires_in": 3600}
        )

    mgr = GuidepointTokenManager(
        token_file,
        client_id="cid",
        client_secret="csec",
        ownership_file=ownership_file,
        http_client_factory=lambda **_kw: _make_httpx_async_client_double(_post_oauth),
    )
    mgr.initialize_from_ownership()
    try:
        assert await mgr.ensure_fresh_token() == "new-tok-1"
        mgr.record_post_refresh_search_ok()
        h = mgr.health()
        assert h["refresh_success_count"] == 1
        assert h["refresh_error_count"] == 0
        assert h["post_refresh_search_ok_count"] == 1
        assert h["tmp_files_count"] == 0
    finally:
        mgr.release_owner_lock()

    mgr2 = GuidepointTokenManager(token_file, client_id="cid", client_secret="csec", ownership_file=ownership_file)
    h2 = mgr2.health()
    assert h2["refresh_success_count"] == 1
    assert h2["post_refresh_search_ok_count"] == 1


@pytest.mark.asyncio
async def test_group_c_short_observation_gating_restart_gap_and_public_stdio(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t_pre = datetime(2026, 11, 28, 11, 57, 0, tzinfo=timezone.utc)
    t_pre2 = t_pre + timedelta(seconds=60)
    t_pre3 = t_pre2 + timedelta(seconds=60)
    t0 = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=60)
    t2 = t1 + timedelta(seconds=60)
    t3 = t2 + timedelta(seconds=60)
    t3b = t3 + timedelta(seconds=60)
    t3c = t3b + timedelta(seconds=60)
    t4 = t3c + timedelta(seconds=420)  # > 300s gap!

    host_live_0 = {
        "ok": True,
        "boot_id": "host-boot-A",
        "draining": False,
        "connector_metrics": {"alphaengine": {"requests": 10, "ok": 9, "errors": 1, "timeouts": 0}},
        "ingest_metrics": {"wiki": {"requests": 1, "ok": 1, "errors": 0, "timeouts": 0}},
        "probes": {
            "guidepoint": {
                "refresh_success_count": 2,
                "refresh_error_count": 0,
                "post_refresh_search_ok_count": 2,
                "owner_lock_held": True,
                "standby": False,
                "tmp_files_count": 0,
            }
        },
    }
    bridge_live_0 = {
        "ok": True,
        "boot_id": "bridge-boot-A",
        "draining": False,
        "route_metrics": {"alphaengine": {"real": 4, "real_ok": 4, "failures": 0, "timeouts": 0}},
        "legacy_forwarded_calls_by_route": {"alphaengine": {"real": 5, "probe": 1, "failures": 0}},
        "legacy_forwarded_ingests_by_target": {"wiki": {"real": 1, "probe": 0, "failures": 0}},
    }

    # Pre-live samples: missing boot_id, draining=True, OR ok=False / cutover_mode_conflict
    # MUST NOT set t_metrics_live, start timing, or accumulate counters!
    state = ops_status_mod.update_short_observation_state(
        {},
        research_host_status=200,
        research_host_health={"ok": True, "draining": False, "connector_metrics": {}, "ingest_metrics": {}},  # missing boot_id!
        legacy_bridge_status=200,
        legacy_bridge_health=bridge_live_0,
        now=t_pre,
    )
    assert state["t_metrics_live"] is None
    assert state["effective_observation_seconds"] == 0.0
    assert state["services"]["legacy_bridge_8960"]["accumulated"] == {}

    state = ops_status_mod.update_short_observation_state(
        state,
        research_host_status=200,
        research_host_health={**host_live_0, "draining": True},
        legacy_bridge_status=200,
        legacy_bridge_health=bridge_live_0,
        now=t_pre2,
    )
    assert state["t_metrics_live"] is None
    assert state["effective_observation_seconds"] == 0.0

    # ok=False or cutover_mode_conflict on HTTP 200 MUST ALSO NOT open baseline or accumulate!
    state = ops_status_mod.update_short_observation_state(
        state,
        research_host_status=200,
        research_host_health={**host_live_0, "ok": False, "status": "cutover_mode_conflict"},
        legacy_bridge_status=200,
        legacy_bridge_health={**bridge_live_0, "ok": True, "bridge_mcp_mode": "conflict"},
        now=t_pre3,
    )
    assert state["t_metrics_live"] is None
    assert state["effective_observation_seconds"] == 0.0
    assert state["pre_live_samples"] == 3
    assert state["services"]["research_host_8951"]["accumulated"] == {}

    # First valid live sample on BOTH sides sets t_metrics_live and snapshots baseline without adding pre-live counts!
    state = ops_status_mod.update_short_observation_state(
        state,
        research_host_status=200,
        research_host_health=host_live_0,
        legacy_bridge_status=200,
        legacy_bridge_health=bridge_live_0,
        now=t0,
    )
    assert state["t_metrics_live"] == t0.isoformat()
    assert state["effective_observation_seconds"] == 0.0
    assert state["services"]["research_host_8951"]["accumulated"] == {}

    # Sample +60s live -> +60s effective, delta = +5 requests
    host_live_1 = {
        **host_live_0,
        "connector_metrics": {"alphaengine": {"requests": 15, "ok": 13, "errors": 2, "timeouts": 1}},
        "probes": {"guidepoint": {**host_live_0["probes"]["guidepoint"], "refresh_success_count": 3}},
    }
    state = ops_status_mod.update_short_observation_state(
        state,
        research_host_status=200,
        research_host_health=host_live_1,
        legacy_bridge_status=200,
        legacy_bridge_health=bridge_live_0,
        now=t1,
    )
    assert state["effective_observation_seconds"] == pytest.approx(60.0)
    assert state["guidepoint"]["refresh_success_delta"] == 1
    assert state["services"]["research_host_8951"]["accumulated"]["connector_metrics"]["alphaengine"]["requests"] == 5
    assert state["services"]["research_host_8951"]["accumulated"]["connector_metrics"]["alphaengine"]["timeouts"] == 1

    # Sample +60s with host restart (new boot_id) -> monotonic accumulation (+4 requests -> total 9 post-baseline)
    host_live_2 = {
        **host_live_1,
        "boot_id": "host-boot-B",
        "connector_metrics": {"alphaengine": {"requests": 4, "ok": 4, "errors": 0, "timeouts": 0}},
    }
    state = ops_status_mod.update_short_observation_state(
        state,
        research_host_status=200,
        research_host_health=host_live_2,
        legacy_bridge_status=200,
        legacy_bridge_health=bridge_live_0,
        now=t2,
    )
    assert state["services"]["research_host_8951"]["accumulated"]["connector_metrics"]["alphaengine"]["requests"] == 9
    assert state["services"]["research_host_8951"]["boot_changes"] == 1
    assert state["effective_observation_seconds"] == pytest.approx(120.0)

    # Sample +60s while legacy bridge is draining=True -> goes to unobserved_seconds, NOT effective!
    state = ops_status_mod.update_short_observation_state(
        state,
        research_host_status=200,
        research_host_health=host_live_2,
        legacy_bridge_status=200,
        legacy_bridge_health={**bridge_live_0, "draining": True},
        now=t3,
    )
    assert state["effective_observation_seconds"] == pytest.approx(120.0)
    assert state["unobserved_seconds"] == pytest.approx(60.0)

    # Recovery sample +60s (from invalid t3 -> valid t3b): interval spanned an invalid sample,
    # so it MUST ALSO go to unobserved_seconds rather than effective_observation_seconds!
    state = ops_status_mod.update_short_observation_state(
        state,
        research_host_status=200,
        research_host_health=host_live_2,
        legacy_bridge_status=200,
        legacy_bridge_health=bridge_live_0,
        now=t3b,
    )
    assert state["effective_observation_seconds"] == pytest.approx(120.0)
    assert state["unobserved_seconds"] == pytest.approx(120.0)

    # Next consecutive valid sample +60s (valid t3b -> valid t3c): NOW counts as +60s effective!
    state = ops_status_mod.update_short_observation_state(
        state,
        research_host_status=200,
        research_host_health=host_live_2,
        legacy_bridge_status=200,
        legacy_bridge_health=bridge_live_0,
        now=t3c,
    )
    assert state["effective_observation_seconds"] == pytest.approx(180.0)
    assert state["unobserved_seconds"] == pytest.approx(120.0)

    # Sample +420s gap > 300s -> deducted into unobserved_seconds
    state = ops_status_mod.update_short_observation_state(
        state,
        research_host_status=200,
        research_host_health=host_live_2,
        legacy_bridge_status=200,
        legacy_bridge_health=bridge_live_0,
        now=t4,
    )
    assert state["unobserved_seconds"] == pytest.approx(540.0)
    assert state["effective_observation_seconds"] == pytest.approx(180.0)

    # Public stdio sampling (`dalton_sec`, `dalton_macro`): separate baseline tracking (unreadable
    # file at opening does NOT dump pre-existing counts into observation period) + cross-worker
    # monotonic accumulation after baseline is established.
    stdio_file = tmp_path / "public_stdio_metrics.json"
    monkeypatch.setenv("DALTON_PUBLIC_STDIO_METRICS_FILE", str(stdio_file))
    obs_file = tmp_path / "short_observation_metrics.json"

    def _fetcher(url: str) -> tuple[int, dict[str, Any]]:
        return (200, host_live_2) if "8951" in url else (200, bridge_live_0)

    # Open baseline at t4 while public stdio file is temporarily unreadable/corrupt
    stdio_file.write_text("{corrupt-json", encoding="utf-8")
    opened = ops_status_mod.sample_short_observation_metrics(
        obs_file,
        public_stdio_metrics_path=stdio_file,
        now=t4,
        fetcher=_fetcher,
    )
    assert opened["public_stdio_baseline_established"] is False
    assert opened["public_stdio_sources"] == {}

    # Next sample recovers with pre-existing historical counts -> MUST establish baseline ONLY (accumulated == 0)!
    stdio_file.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "series_id": "s-pre",
                "sources": {
                    "dalton_sec": {
                        "series_id": "s-pre",
                        "workers": {"pre-worker": {"requests": 40, "ok": 39, "failures": 1, "timeouts": 0}},
                    },
                    "dalton_macro": {
                        "series_id": "s-pre",
                        "workers": {"pre-worker": {"requests": 10, "ok": 9, "failures": 1, "timeouts": 0}},
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    baselined = ops_status_mod.sample_short_observation_metrics(
        obs_file,
        public_stdio_metrics_path=stdio_file,
        now=t4 + timedelta(seconds=30),
        fetcher=_fetcher,
    )
    assert baselined["public_stdio_baseline_established"] is True
    assert baselined["public_stdio_sources"]["dalton_sec"]["baseline_established"] is True
    assert baselined["public_stdio_sources"]["dalton_sec"]["accumulated"] == {
        "requests": 0,
        "ok": 0,
        "failures": 0,
        "timeouts": 0,
    }
    assert baselined["public_stdio_sources"]["dalton_macro"]["accumulated"] == {
        "requests": 0,
        "ok": 0,
        "failures": 0,
        "timeouts": 0,
    }

    from src.dalton.public_stdio_metrics import record_public_stdio_trace_outcomes

    sem = asyncio.Semaphore(2)
    # Data-map probes write ONLY to `probes` (`public_stdio_probes`) and MUST NOT inflate real counts!
    monkeypatch.setattr(data_map_health_mod, "_PROCESS_STDIO_BOOT_ID", "probe-worker-A")
    await data_map_health_mod._run_single_probe(
        "sec_filings", "filing", lambda: asyncio.sleep(0, result={"latest_date": "2026-11-28"}), sem=sem, timeout_s=5.0
    )

    async def _fail_macro() -> dict[str, Any]:
        raise RuntimeError("upstream 500")

    await data_map_health_mod._run_single_probe("fred", "macro", _fail_macro, sem=sem, timeout_s=5.0)
    await data_map_health_mod._run_single_probe("treasury", "macro", lambda: asyncio.sleep(0.5), sem=sem, timeout_s=0.05)

    after_probes = ops_status_mod.sample_short_observation_metrics(
        obs_file,
        public_stdio_metrics_path=stdio_file,
        now=t4 + timedelta(seconds=45),
        fetcher=_fetcher,
    )
    # Real tool-call deltas MUST remain 0 after data-map probes!
    assert after_probes["public_stdio_sources"]["dalton_sec"]["accumulated"] == {
        "requests": 0,
        "ok": 0,
        "failures": 0,
        "timeouts": 0,
    }
    assert after_probes["public_stdio_sources"]["dalton_macro"]["accumulated"] == {
        "requests": 0,
        "ok": 0,
        "failures": 0,
        "timeouts": 0,
    }
    assert "dalton_sec" in after_probes["public_stdio_probes"]
    assert "dalton_macro" in after_probes["public_stdio_probes"]

    # Real tool calls across two workers (success, failure, timeout) increment `public_stdio_sources` monotonically!
    record_public_stdio_trace_outcomes(
        [
            {"server": "dalton_sec", "tool": "list_filings"},
            {"server": "dalton_macro", "tool": "get_fred_series", "outcome": "error", "error_code": "upstream_error"},
        ],
        boot_id="worker-A-boot",
    )
    record_public_stdio_trace_outcomes(
        [
            {"server": "dalton_sec", "tool": "get_company_facts"},
            {"server": "dalton_macro", "tool": "get_treasury_data", "outcome": "timeout", "error_code": "timeout"},
        ],
        boot_id="worker-B-boot",
    )

    persisted = ops_status_mod.sample_short_observation_metrics(
        obs_file,
        public_stdio_metrics_path=stdio_file,
        now=t4 + timedelta(seconds=60),
        fetcher=_fetcher,
    )
    stdio_out = persisted["public_stdio_sources"]
    assert stdio_out["dalton_sec"]["accumulated"]["ok"] == 2
    assert stdio_out["dalton_sec"]["accumulated"]["failures"] == 0
    assert stdio_out["dalton_macro"]["accumulated"]["failures"] == 2
    assert stdio_out["dalton_macro"]["accumulated"]["timeouts"] == 1

    # Real legacy bridge local route_metrics tracks real calls, failures & timeouts
    bridge = _make_bridge(tmp_path)
    _clean_env(monkeypatch, app_env="dalton")
    res_bad = await bridge.handle_tools_call(1, {"name": "unknown_tool", "arguments": {}})
    assert res_bad["result"]["isError"] is True
    rm = bridge.route_metrics_snapshot()
    assert rm["unknown_tool"]["real"] == 1
    assert rm["unknown_tool"]["failures"] == 1


# ---------------------------------------------------------------------------
# (d) gcal Internal Routes & Bidirectional legacy_gws Event Cleanup
# ---------------------------------------------------------------------------


def test_group_d_gcal_internal_routes_admin_isolation_and_capability_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", "host-mcp-secret")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "host-admin-secret")
    monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(tmp_path / "handoff-journal.json"))
    monkeypatch.setenv("DALTON_GUIDEPOINT_OWNERSHIP_FILE", str(tmp_path / "handoff-journal.json"))

    app = _make_host_app(tmp_path)
    client = TestClient(app)

    # 1. MCP token rejected on /internal/tracker-calendar/runtime-info
    resp_mcp = client.get(
        "/internal/tracker-calendar/runtime-info",
        headers={"Authorization": "Bearer host-mcp-secret"},
    )
    assert resp_mcp.status_code in (401, 403)

    # 2. Admin token succeeds in b4_forwarding when FUND_AUTOMATIONS is ON
    resp_admin = client.get(
        "/internal/tracker-calendar/runtime-info",
        headers={"Authorization": "Bearer host-admin-secret"},
    )
    assert resp_admin.status_code == 200
    assert resp_admin.json()["ok"] is True

    # 3. /admin/alphaengine/prepare-handoff rejects MCP token and accepts admin token
    resp_ae_mcp = client.get(
        "/admin/alphaengine/prepare-handoff",
        headers={"Authorization": "Bearer host-mcp-secret"},
    )
    assert resp_ae_mcp.status_code in (401, 403)
    resp_ae_admin = client.get(
        "/admin/alphaengine/prepare-handoff",
        headers={"Authorization": "Bearer host-admin-secret"},
    )
    assert resp_ae_admin.status_code == 200
    assert resp_ae_admin.json()["ok"] is True

    # 4. Disabling FUND_AUTOMATIONS blocks /internal/tracker-calendar/* with 403
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "false")
    app_off = _make_host_app(tmp_path)
    client_off = TestClient(app_off)
    resp_off = client_off.get(
        "/internal/tracker-calendar/runtime-info",
        headers={"Authorization": "Bearer host-admin-secret"},
    )
    assert resp_off.status_code in (403, 404)


@pytest.mark.asyncio
async def test_item8_legacy_gws_bidirectional_event_cleanup_cutover_and_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_GCAL_CALENDAR_ID", "cal-secret-id@group.calendar.google.com")
    monkeypatch.setenv("DALTON_GCAL_BACKEND", "legacy_gws")

    store: dict[str, dict[str, Any]] = {}

    async def _shared_gws_exec(argv: list[str], _timeout: float) -> tuple[int, bytes, bytes]:
        op = argv[3]
        params = json.loads(argv[argv.index("--params") + 1])
        if op == "insert":
            body = json.loads(argv[argv.index("--json") + 1])
            eid = f"ev_{len(store) + 1:05d}"
            ev = {"id": eid, **body}
            store[eid] = ev
            return 0, json.dumps(ev).encode("utf-8"), b""
        if op == "get":
            eid = params["eventId"]
            if eid not in store:
                return 1, b"", b"Error 404 Not Found"
            return 0, json.dumps(store[eid]).encode("utf-8"), b""
        if op == "delete":
            eid = params["eventId"]
            store.pop(eid, None)
            return 0, b"", b""
        return 0, json.dumps({"items": list(store.values())}).encode("utf-8"), b""

    async def _runner_proto(argv: list[str], timeout_s: float) -> tuple[int, bytes, bytes]:
        raise NotImplementedError

    gws_double = create_autospec(_runner_proto)
    gws_double.side_effect = _shared_gws_exec

    bridge = _make_bridge(tmp_path)
    fake_gws_bin = tmp_path / "gws"
    fake_gws_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    bridge.cfg.gws_bin = fake_gws_bin
    monkeypatch.setattr(bridge, "_exec_gws", gws_double)

    office = OfficeConnector(
        data_root=tmp_path,
        gws_bin=fake_gws_bin,
        gws_runner=gws_double,
        environ={"DALTON_GCAL_CALENDAR_ID": "cal-secret-id@group.calendar.google.com", "DALTON_GCAL_BACKEND": "legacy_gws"},
    )

    # Direction 1 (Cutover :8960 -> :8951): event inserted by legacy bridge + old-marker events
    ins_legacy = await bridge._gcal_run(
        {
            "summary": "NVIDIA (NVDA) Earnings — Q3 FY26",
            "description": "Earnings date confirmed",
            "start": {"date": "2026-11-28"},
            "end": {"date": "2026-11-29"},
        },
        "insert_event",
        10.0,
    )
    assert ins_legacy["ok"] is True
    eid_legacy = ins_legacy["data"]["id"]
    assert "Created by Dalton earnings tracker" in store[eid_legacy]["description"]

    # Seed old-marker event ("扫描日期：") and non-tracker event
    store["ev_old_0001"] = {
        "id": "ev_old_0001",
        "summary": "Apple (AAPL) Earnings — Q4 FY26",
        "description": "扫描日期：2026-10-01",
    }
    store["ev_personal_1"] = {
        "id": "ev_personal_1",
        "summary": "Team Lunch",
        "description": "Personal calendar event",
    }

    # :8951 OfficeConnector deletes BOTH legacy-created event and old-marker event
    del_cut1 = await office.call_tool(
        "gcal", {"operation": "delete_event", "event_id": eid_legacy}, active_caps=frozenset({CapabilityId.FUND_AUTOMATIONS})
    )
    assert del_cut1["ok"] is True and del_cut1["data"]["deleted"] is True
    del_cut2 = await office.call_tool(
        "gcal", {"operation": "delete_event", "event_id": "ev_old_0001"}, active_caps=frozenset({CapabilityId.FUND_AUTOMATIONS})
    )
    assert del_cut2["ok"] is True and del_cut2["data"]["deleted"] is True

    # :8951 refuses non-tracker event with exact legacy contract & returns event_not_found on 404
    del_refused = await office.call_tool(
        "gcal", {"operation": "delete_event", "event_id": "ev_personal_1"}, active_caps=frozenset({CapabilityId.FUND_AUTOMATIONS})
    )
    assert del_refused["ok"] is False
    assert del_refused["error_code"] == "refused_not_tracker_event"
    assert del_refused["error_category"] == "没有匹配"
    del_404 = await office.call_tool(
        "gcal", {"operation": "delete_event", "event_id": "ev_missing_99"}, active_caps=frozenset({CapabilityId.FUND_AUTOMATIONS})
    )
    assert del_404["ok"] is False
    assert del_404["error_code"] == "event_not_found"

    # Direction 2 (Rollback :8951 -> :8960): event inserted by :8951 deleted cleanly by :8960
    ins_host = await office.call_tool(
        "gcal",
        {
            "operation": "insert_event",
            "summary": "Meta (META) Earnings — Q4 FY26",
            "description": "Host-inserted earnings event",
            "start": {"date": "2026-12-01"},
            "end": {"date": "2026-12-02"},
        },
        active_caps=frozenset({CapabilityId.FUND_AUTOMATIONS}),
    )
    assert ins_host["ok"] is True
    eid_host = ins_host["data"]["id"]
    assert bridge_mod._gcal_is_tracker(store[eid_host]) is True
    del_rb = await bridge._gcal_run({"event_id": eid_host}, "delete_event", 10.0)
    assert del_rb["ok"] is True and del_rb["data"]["deleted"] is True


@pytest.mark.asyncio
async def test_group_d_tracker_calendar_backend_callback_routing_and_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_BRIDGE_URL", "http://127.0.0.1:8960")
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "legacy-admin-tok")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "host-admin-tok")

    called: list[tuple[str, str]] = []

    async def _post_stub(url: str, **kwargs: Any) -> Any:
        headers = kwargs.get("headers") or {}
        called.append((url, str(headers.get("Authorization") or "")))
        return _make_httpx_response_double(200, {"ok": True, "payload": {"ok": True, "data": {"events": []}}})

    client_double = _make_httpx_async_client_double(_post_stub)

    payload_steady, _ = await tracker_cal_mod.execute_tracker_calendar_legacy_gws(
        operation="list_events", arguments={}, http_client=client_double
    )
    assert payload_steady["ok"] is True
    assert called[-1][0].startswith("http://127.0.0.1:8960/internal/tracker-calendar/legacy-gws")
    assert called[-1][1] == "Bearer legacy-admin-tok"

    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
    payload_b4, _ = await tracker_cal_mod.execute_tracker_calendar_legacy_gws(
        operation="list_events", arguments={}, http_client=client_double
    )
    assert payload_b4["ok"] is True
    assert called[-1][0].startswith("http://127.0.0.1:8951/internal/tracker-calendar/legacy-gws")
    assert called[-1][1] == "Bearer host-admin-tok"

    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "false")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "full")
    payload_rb, _ = await tracker_cal_mod.execute_tracker_calendar_legacy_gws(
        operation="list_events", arguments={}, http_client=client_double
    )
    assert payload_rb["ok"] is True
    assert called[-1][0].startswith("http://127.0.0.1:8960/internal/tracker-calendar/legacy-gws")
    assert called[-1][1] == "Bearer legacy-admin-tok"


# ---------------------------------------------------------------------------
# (e) Parameterized 3-State Forwarding (Items 2 & 9), Xueqiu (Item 6),
#     Env & Redaction (Item 7), Single-Deadline & Reap (Item 10),
#     Transcript Cache/Reminder & Market Regime Parity (Item 11),
#     Real Core Package Export Verification (Item 14)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state_kind",
    ["b3b_steady", "b4_forwarding", "rollback_to_b3b_steady"],
)
async def test_item2_and_item9_three_state_forwarding_matrix(
    state_kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", "host-mcp-tok")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "host-admin-tok")
    if state_kind == "b4_forwarding":
        monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
        monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
    elif state_kind == "rollback_to_b3b_steady":
        # Simulate transitioning into b4_forwarding and rolling back to b3b_steady
        monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
        monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
        monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "false")
        monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "full")

    bridge = _make_bridge(tmp_path)
    captured: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    async def _post_side_effect(url: str, **kwargs: Any) -> Any:
        body = kwargs.get("json") or {}
        headers = kwargs.get("headers") or {}
        captured.append((url, body, headers))
        if "/ingest/" in url:
            return _make_httpx_response_double(200, {"ok": True, "ingested": True})
        return _make_httpx_response_double(
            200,
            {
                "jsonrpc": "2.0",
                "id": body.get("id"),
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": True, "status": "ok", "results": []})}],
                    "structuredContent": {"ok": True, "status": "ok", "results": []},
                    "isError": False,
                },
            },
        )

    bridge._research_host_http = _make_httpx_async_client_double(_post_side_effect)

    # All 7 Batch 3b host MCP routes MUST forward in ALL 3 states using lane-120 mapping
    expected_routes = [
        ("company-wiki", {"route": "company-wiki", "operation": "search", "query": "NVDA"}, "/mcp/company-wiki", "search"),
        ("guidepoint", {"route": "guidepoint", "operation": "search_library", "query": "NVDA"}, "/mcp/guidepoint", "search_library"),
        ("sales-notes", {"route": "sales-notes", "operation": "search", "query": "NVDA"}, "/mcp/sales-notes", "search"),
        ("sales-mail", {"route": "sales-mail", "operation": "search", "query": "NVDA"}, "/mcp/federated", "sales_mail"),
        ("tmtb", {"route": "tmtb", "operation": "search", "query": "NVDA"}, "/mcp/tmtb", "search"),
        ("funda-ai", {"route": "funda-ai", "operation": "search", "query": "NVDA"}, "/mcp/funda-ai", "search"),
        ("all", {"route": "all", "operation": "search", "query": "NVDA"}, "/mcp/federated", "search"),
    ]
    for idx, (_r, args, exp_suffix, exp_tool) in enumerate(expected_routes, start=1):
        reply = await bridge.handle_tools_call(idx, {"name": "research", "arguments": args})
        assert reply["result"]["isError"] is False
        last_url, last_body, last_hdrs = captured[-1]
        assert last_url.endswith(exp_suffix), f"{state_kind}: {args['route']} expected {exp_suffix}, got {last_url}"
        assert last_body["params"]["name"] == exp_tool
        assert last_hdrs["Authorization"] == "Bearer host-mcp-tok"

    # Both ingest routes MUST forward in ALL 3 states
    cw, pw = await bridge.handle_wiki_ingest({"title": "Note"})
    assert cw == 200 and pw["ok"] is True and captured[-1][0].endswith("/ingest/wiki")
    cs, ps = await bridge.handle_sales_notes_ingest({"title": "Note"})
    assert cs == 200 and ps["ok"] is True and captured[-1][0].endswith("/ingest/sales-notes")

    # Guidepoint non-search ops (`get_document`, `list_filters`) explicitly rejected (never forwarded!)
    before_gp_cnt = len(captured)
    for unsupported_op in ("get_document", "list_filters"):
        r_gp = await bridge.handle_tools_call(
            99,
            {"name": "research", "arguments": {"route": "guidepoint", "operation": unsupported_op, "query": "NVDA"}},
        )
        sc_gp = r_gp["result"]["structuredContent"]
        assert r_gp["result"]["isError"] is True
        assert sc_gp["error_code"] in ("invalid_operation", "unsupported_operation")
        assert sc_gp["accepted_operations"] == ["search_library"]
        # Direct forwarding helper also returns explicit unsupported_operation
        r_fwd_gp = await bridge._forward_research_host_mcp(
            req_id=100,
            route="guidepoint",
            operation=unsupported_op,
            call_args={"query": "NVDA"},
            eff_timeout=10,
            remaining_budget_s=10.0,
            raw_caller_token=None,
            corr_id="corr-gp-1",
        )
        sc_fwd_gp = r_fwd_gp["result"]["structuredContent"]
        assert sc_fwd_gp["status"] == "unsupported_operation"
        assert sc_fwd_gp["error_code"] == "unsupported_operation"
        assert sc_fwd_gp["accepted_operations"] == ["search_library"]
    assert len(captured) == before_gp_cnt


@pytest.mark.asyncio
async def test_item9_guidepoint_connector_non_search_unsupported(tmp_path: Path) -> None:
    mgr = GuidepointTokenManager(tmp_path / "gp_tokens.json")
    conn = GuidepointConnector(token_manager=mgr)
    for bad_tool in ("get_document", "list_filters"):
        res = await conn.call_tool(bad_tool, {"doc_id": "123"}, active_caps=frozenset({CapabilityId.GUIDEPOINT}))
        assert res["ok"] is False
        assert res["status"] == "unsupported_operation"
        assert res["error_code"] == "unsupported_operation"
        assert res["accepted_operations"] == ["search_library"]


@pytest.mark.asyncio
async def test_group_e_legacy_bridge_forward_migrated_and_discord_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", "host-mcp-tok")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "host-admin-tok")

    bridge = _make_bridge(tmp_path)
    captured_posts: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    async def _post_side_effect(url: str, **kwargs: Any) -> Any:
        body = kwargs.get("json") or {}
        headers = kwargs.get("headers") or {}
        captured_posts.append((url, body, headers))
        if "/ingest/" in url:
            return _make_httpx_response_double(200, {"ok": True, "ingested": True})
        return _make_httpx_response_double(
            200,
            {
                "jsonrpc": "2.0",
                "id": body.get("id"),
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": True, "forwarded": True})}],
                    "structuredContent": {"ok": True, "forwarded": True},
                    "isError": False,
                },
            },
        )

    bridge._research_host_http = _make_httpx_async_client_double(_post_side_effect)

    r_real = await bridge.handle_tools_call(
        10,
        {"name": "research", "arguments": {"route": "alphaengine", "operation": "search_library", "query": "NVDA"}},
        raw_caller_token="signed-caller-tok",
        is_controlled_probe=False,
    )
    assert r_real["result"]["isError"] is False
    assert captured_posts[-1][0].endswith("/mcp/alphaengine")
    assert captured_posts[-1][2]["Authorization"] == "Bearer host-mcp-tok"
    assert captured_posts[-1][2]["X-Dalton-Caller-Token"] == "signed-caller-tok"

    r_probe = await bridge.handle_tools_call(
        11,
        {"name": "finance", "arguments": {"route": "estimates", "ticker": "NVDA"}},
        is_controlled_probe=True,
    )
    assert r_probe["result"]["isError"] is False
    assert captured_posts[-1][0].endswith("/mcp/estimates")
    assert captured_posts[-1][2]["X-Dalton-Ops-Controlled-Probe"] == "1"

    r_sec = await bridge.handle_tools_call(12, {"name": "finance", "arguments": {"route": "sec", "query": "NVDA"}})
    assert r_sec["result"]["isError"] is True
    assert r_sec["result"]["structuredContent"]["status"] == "route_migrated"

    r_cat = await bridge.handle_tools_call(13, {"name": "catalog", "arguments": {}})
    assert r_cat["result"]["isError"] is True
    assert r_cat["result"]["structuredContent"]["status"] == "route_migrated"

    c_w, p_w = await bridge.handle_wiki_ingest({"title": "Note"}, is_controlled_probe=False)
    assert c_w == 200 and p_w["ok"] is True
    assert captured_posts[-1][0].endswith("/ingest/wiki")
    assert captured_posts[-1][2]["Authorization"] == "Bearer host-admin-tok"

    c_sn, p_sn = await bridge.handle_sales_notes_ingest({"title": "Sales"}, is_controlled_probe=True)
    assert c_sn == 200 and p_sn["ok"] is True
    assert captured_posts[-1][0].endswith("/ingest/sales-notes")

    fwd_calls = bridge.legacy_forwarded_calls_snapshot()
    assert fwd_calls["alphaengine"]["real"] == 1 and fwd_calls["alphaengine"]["probe"] == 0
    assert fwd_calls["estimates"]["real"] == 0 and fwd_calls["estimates"]["probe"] == 1
    fwd_ingests = bridge.legacy_forwarded_ingests_snapshot()
    assert fwd_ingests["wiki"]["real"] == 1 and fwd_ingests["sales-notes"]["probe"] == 1

    # discord_only mode contract
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "discord_only")
    _int_caller_do = {"user": "u-int", "tier": "internal", "_caller_verified": True}
    tools = await bridge.get_filtered_tools(caller_identity=_int_caller_do)
    assert len(tools) == 1
    assert tools[0]["name"] == "research"
    assert tools[0]["inputSchema"]["properties"]["route"]["enum"] == ["discord-history"]

    r_mig = await bridge.handle_tools_call(
        20,
        {"name": "research", "arguments": {"route": "alphaengine", "query": "NVDA"}},
        caller_identity=_int_caller_do,
    )
    sc_mig = r_mig["result"]["structuredContent"]
    assert r_mig["result"]["isError"] is True
    assert sc_mig["status"] == "route_migrated"
    assert sc_mig["error_code"] == "bridge_mcp_discord_only"
    assert sc_mig["accepted_routes"] == ["discord-history"]

    r_unk = await bridge.handle_tools_call(
        21,
        {"name": "unknown_tool", "arguments": {"route": "bogus_route"}},
        caller_identity=_int_caller_do,
    )
    sc_unk = r_unk["result"]["structuredContent"]
    assert r_unk["result"]["isError"] is True
    assert sc_unk["status"] == "invalid_arguments"
    assert sc_unk["error_code"] == "bridge_mcp_discord_only"
    assert sc_unk["accepted_routes"] == ["discord-history"]

    c_w_do, p_w_do = await bridge.handle_wiki_ingest({"title": "Note"})
    assert c_w_do == 410 and p_w_do["error_code"] == "route_migrated"
    c_sn_do, p_sn_do = await bridge.handle_sales_notes_ingest({"title": "Sales"})
    assert c_sn_do == 410 and p_sn_do["error_code"] == "route_migrated"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "op,args,expected_tail",
    [
        ("posts", {"ticker": "SH600519", "pages": 2}, ["--json", "posts", "SH600519", "--pages", "2"]),
        ("post", {"url": "https://xueqiu.com/123456/789012"}, ["--json", "post", "https://xueqiu.com/123456/789012"]),
        ("comments", {"post_id": "789012", "pages": 3}, ["--json", "comments", "789012", "--pages", "3"]),
        ("search", {"query": "AI算力", "pages": 2}, ["search", "AI算力", "--pages", "2", "--json"]),
        ("user", {"url": "https://xueqiu.com/u/123456", "pages": 2}, ["--json", "user", "https://xueqiu.com/u/123456", "--pages", "2"]),
    ],
)
async def test_item6_xueqiu_five_ops_match_legacy_bridge_cli(
    op: str,
    args: dict[str, Any],
    expected_tail: list[str],
    tmp_path: Path,
) -> None:
    bridge = _make_bridge(tmp_path)
    bridge.cfg.research_code = tmp_path
    bridge.cfg.xueqiu_script = (tmp_path / "scripts" / "xueqiu_posts.py").resolve()
    bridge.cfg.python_bin = sys.executable

    captured_cmds: list[list[str]] = []

    async def _runner_proto(cmd: list[str], timeout_s: float, route: str) -> tuple[int, bytes, bytes]:
        raise NotImplementedError

    runner = create_autospec(_runner_proto)

    async def _run_se(cmd: list[str], _timeout_s: float, _route: str) -> tuple[int, bytes, bytes]:
        captured_cmds.append(list(cmd))
        return 0, json.dumps({"ok": True, "items": []}).encode("utf-8"), b""

    runner.side_effect = _run_se
    comm = CommunityConnector(data_root=tmp_path, code_root=tmp_path, environ={}, runner=runner)
    assert comm.xueqiu_script == (tmp_path / "scripts" / "xueqiu_posts.py").resolve()

    res = await comm.call_tool("xueqiu", {"operation": op, **args}, active_caps=frozenset({CapabilityId.COMMUNITY_SOURCES}))
    assert res["ok"] is True
    assert captured_cmds[-1][2:] == expected_tail

    legacy_cmd = bridge._validate_and_build_community_cmd("xueqiu", {"route": "xueqiu", "operation": op, **args})
    assert captured_cmds[-1] == legacy_cmd


@pytest.mark.asyncio
async def test_item7_community_env_filtering_and_token_redaction_for_community_and_alphaengine(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    canary = "SECRET_CANARY_TOKEN_987654"
    base_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "DALTON_BRIDGE_TOKEN": canary,
        "DALTON_RESEARCH_HOST_TOKEN": canary,
        "DALTON_RESEARCH_ADMIN_TOKEN": canary,
        "OPENAI_API_KEY": canary,
        "FEISHU_APP_SECRET": canary,
        "FIRECRAWL_API_KEY": "fc-secret-only-employee",
        "CLAUDECODE": "1",
        "CLAUDE_CODE_ENTRYPOINT": "cli",
    }

    # 1. Community env filtering: ONLY employee gets FIRECRAWL_API_KEY; all other secrets stripped
    comm_env_check = CommunityConnector(data_root=tmp_path, code_root=tmp_path, environ=base_env)
    env_xq = comm_env_check._build_subprocess_env("xueqiu")
    assert "FIRECRAWL_API_KEY" not in env_xq
    for forbidden in (
        "DALTON_BRIDGE_TOKEN",
        "DALTON_RESEARCH_HOST_TOKEN",
        "DALTON_RESEARCH_ADMIN_TOKEN",
        "OPENAI_API_KEY",
        "FEISHU_APP_SECRET",
        "CLAUDECODE",
        "CLAUDE_CODE_ENTRYPOINT",
    ):
        assert forbidden not in env_xq
    env_emp = comm_env_check._build_subprocess_env("employee")
    assert env_emp.get("FIRECRAWL_API_KEY") == "fc-secret-only-employee"
    assert "DALTON_RESEARCH_HOST_TOKEN" not in env_emp
    assert "OPENAI_API_KEY" not in env_emp

    # 2. Community error redaction (stderr, upstream JSON error, OSError): canary NEVER in response or logs
    async def _runner_proto(cmd: list[str], timeout_s: float, route: str) -> tuple[int, bytes, bytes]:
        raise NotImplementedError

    for scenario in ("nonzero_stderr", "json_ok_false", "oserror"):
        caplog.clear()
        runner = create_autospec(_runner_proto)
        if scenario == "nonzero_stderr":
            runner.return_value = (1, b"", f"auth failed bearer {canary}".encode("utf-8"))
        elif scenario == "json_ok_false":
            runner.return_value = (0, json.dumps({"ok": False, "error": f"upstream leak {canary}"}).encode("utf-8"), b"")
        else:
            runner.side_effect = OSError(f"cannot exec with {canary}")
        comm = CommunityConnector(data_root=tmp_path, code_root=tmp_path, environ=base_env, runner=runner)
        with caplog.at_level(logging.DEBUG):
            res = await comm.call_tool(
                "xueqiu",
                {"operation": "posts", "ticker": "NVDA"},
                active_caps=frozenset({CapabilityId.COMMUNITY_SOURCES}),
            )
        assert res["ok"] is False
        assert res.get("error_code")
        assert canary not in json.dumps(res, ensure_ascii=False)
        assert canary not in caplog.text

    # 3. AlphaEngine error redaction (RPC error, tool isError, httpx.HTTPError): canary NEVER in response or logs
    ownership_file = tmp_path / "ae-redact-journal.json"
    ownership_file.write_text(json.dumps({"alphaengine_target_owner": "research_host_8951"}), encoding="utf-8")

    for ae_case in ("rpc_error", "tool_error", "http_exc"):
        caplog.clear()

        async def _ae_fail_post(_url: str, **kwargs: Any) -> Any:
            body = kwargs.get("json") or {}
            req_id = body.get("id", 1)
            if body.get("method") == "initialize":
                return _make_httpx_response_double(200, {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2024-11-05"}})
            if ae_case == "rpc_error":
                return _make_httpx_response_double(200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": f"bad token {canary}"}})
            if ae_case == "tool_error":
                return _make_httpx_response_double(
                    200,
                    {"jsonrpc": "2.0", "id": req_id, "result": {"isError": True, "content": [{"type": "text", "text": f"secret {canary}"}]}},
                )
            raise httpx.ConnectError(f"failed connecting with token={canary}")

        ae = AlphaEngineConnector(
            cache_db=tmp_path / f"ae_{ae_case}.sqlite3",
            usage_file=tmp_path / f"u_{ae_case}.json",
            alphaengine_usage_file=tmp_path / f"au_{ae_case}.jsonl",
            query_log_dir=tmp_path / f"q_{ae_case}",
            ownership_file=ownership_file,
            http_client_factory=lambda **_kw: _make_httpx_async_client_double(_ae_fail_post),
        )
        ae.initialize_from_ownership()
        try:
            with caplog.at_level(logging.DEBUG):
                r = await ae.call_tool("list_filters", {"filter_type": "industries"}, active_caps=frozenset({CapabilityId.ALPHAENGINE}))
            assert r["ok"] is False
            assert r.get("error_code")
            assert canary not in json.dumps(r, ensure_ascii=False)
            assert canary not in caplog.text
        finally:
            ae.release_owner_lock()


@pytest.mark.asyncio
async def test_item10_single_deadline_and_real_subprocess_group_reap_before_inflight_zero(
    tmp_path: Path,
) -> None:
    # 1. Single deadline shared across semaphore wait + execution on CommunityConnector
    observed_rem: list[float] = []

    async def _runner_proto(cmd: list[str], timeout_s: float, route: str) -> tuple[int, bytes, bytes]:
        raise NotImplementedError

    runner = create_autospec(_runner_proto)

    async def _se(_cmd: list[str], timeout_s: float, _route: str) -> tuple[int, bytes, bytes]:
        observed_rem.append(timeout_s)
        return 0, json.dumps({"ok": True, "items": []}).encode("utf-8"), b""

    runner.side_effect = _se
    comm = CommunityConnector(data_root=tmp_path, code_root=tmp_path, environ={}, runner=runner)
    # Occupy all 2 slots of xueqiu semaphore for 0.15s
    await comm._route_sems["xueqiu"].acquire()
    await comm._route_sems["xueqiu"].acquire()

    async def _release_soon() -> None:
        await asyncio.sleep(0.15)
        comm._route_sems["xueqiu"].release()
        comm._route_sems["xueqiu"].release()

    rel_task = asyncio.create_task(_release_soon())
    ctx_tok = CURRENT_CALLER_HEADERS.set({"x-dalton-request-timeout-ms": "300"})
    try:
        res = await comm.call_tool(
            "xueqiu",
            {"operation": "posts", "ticker": "NVDA", "timeout": 10},
            active_caps=frozenset({CapabilityId.COMMUNITY_SOURCES}),
        )
    finally:
        CURRENT_CALLER_HEADERS.reset(ctx_tok)
    await rel_task
    assert res["ok"] is True
    assert observed_rem and observed_rem[-1] < 0.22, f"Expected shrunk remaining timeout, got {observed_rem}"

    # 2. Real CLI subprocess timeout reaps entire process group BEFORE inflight returns to 0!
    pid_file = tmp_path / "spawned_child.pid"
    slow_script = tmp_path / "scripts" / "xueqiu_posts.py"
    slow_script.parent.mkdir(parents=True, exist_ok=True)
    slow_script.write_text(
        f"import os, subprocess, sys, time\n"
        f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"open({str(pid_file)!r}, 'w').write(f'{{os.getpid()}},{{child.pid}}')\n"
        f"time.sleep(30)\n",
        encoding="utf-8",
    )
    comm_real = CommunityConnector(data_root=tmp_path, code_root=tmp_path, environ={"PATH": os.environ.get("PATH", "/usr/bin:/bin")})
    res_to = await comm_real.call_tool(
        "xueqiu",
        {"operation": "posts", "ticker": "NVDA", "timeout": 0.35},
        active_caps=frozenset({CapabilityId.COMMUNITY_SOURCES}),
    )
    assert res_to["ok"] is False
    assert res_to["status"] == "timeout"
    assert comm_real.inflight == 0
    if pid_file.is_file():
        pids = [int(x) for x in pid_file.read_text(encoding="utf-8").strip().split(",") if x.isdigit()]
        for pid in pids:
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)

    # 3. Multi-step OfficeConnector._gcal_delete shares a single deadline across get + delete
    gcal_timeouts: list[float] = []

    async def _gws_proto(argv: list[str], timeout_s: float) -> tuple[int, bytes, bytes]:
        raise NotImplementedError

    gws_double = create_autospec(_gws_proto)

    async def _gws_se(argv: list[str], timeout_s: float) -> tuple[int, bytes, bytes]:
        gcal_timeouts.append(timeout_s)
        if argv[3] == "get":
            await asyncio.sleep(0.12)
            return 0, json.dumps({
                "id": "ev_12345",
                "summary": "NVIDIA (NVDA) Earnings — Q3 FY26",
                "description": "Created by Dalton earnings tracker",
            }).encode("utf-8"), b""
        return 0, b"", b""

    gws_double.side_effect = _gws_se
    office = OfficeConnector(
        data_root=tmp_path,
        gws_runner=gws_double,
        environ={"DALTON_GCAL_CALENDAR_ID": "cal-1", "DALTON_GCAL_BACKEND": "legacy_gws"},
    )
    res_del = await office.call_tool(
        "gcal",
        {"operation": "delete_event", "event_id": "ev_12345", "timeout": 0.30},
        active_caps=frozenset({CapabilityId.FUND_AUTOMATIONS}),
    )
    assert res_del["ok"] is True
    assert len(gcal_timeouts) == 2 and gcal_timeouts[1] < gcal_timeouts[0] - 0.08

    # 4. EstimatesConnector & CnHkConnector honor X-Dalton-Request-Timeout-Ms and zero inflight after exec
    est_runner = create_autospec(_gws_proto)
    est_runner.return_value = (0, json.dumps({"ok": True, "ticker": "NVDA", "eps": 4.2}).encode("utf-8"), b"")
    est_conn = EstimatesConnector(code_root=tmp_path, runner=est_runner)
    cnhk_runner = create_autospec(_gws_proto)
    cnhk_runner.return_value = (0, json.dumps({"ok": True, "rows": []}).encode("utf-8"), b"")
    cnhk_conn = CnHkConnector(code_root=tmp_path, runner=cnhk_runner)
    hdr_tok = CURRENT_CALLER_HEADERS.set({"x-dalton-request-timeout-ms": "2500"})
    try:
        r_est = await est_conn.call_tool("consensus", {"ticker": "NVDA"}, active_caps=frozenset({CapabilityId.ESTIMATES}))
        r_cnhk = await cnhk_conn.call_tool("quote", {"ticker": "600519"}, active_caps=frozenset({CapabilityId.CN_HK}))
    finally:
        CURRENT_CALLER_HEADERS.reset(hdr_tok)
    assert r_est["ok"] is True and est_conn.inflight == 0
    assert r_cnhk["ok"] is True and cnhk_conn.inflight == 0
    assert est_runner.await_args.args[1] <= 2.6
    assert cnhk_runner.await_args.args[1] <= 2.6


@pytest.mark.asyncio
async def test_item11_transcript_cache_singleflight_breaker_soft_reminder_and_market_regime_parity(
    tmp_path: Path,
) -> None:
    # 1. AlphaEngine transcript: cache hit, singleflight dedup, session soft reminder, circuit breaker
    ownership_file = tmp_path / "ae-t-journal.json"
    ownership_file.write_text(json.dumps({"alphaengine_target_owner": "research_host_8951"}), encoding="utf-8")
    upstream_calls = [0]
    fail_mode = [False]
    gate = asyncio.Event()
    gate.set()

    async def _ae_post(_url: str, **kwargs: Any) -> Any:
        body = kwargs.get("json") or {}
        req_id = body.get("id", 1)
        if body.get("method") == "initialize":
            return _make_httpx_response_double(200, {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2024-11-05"}})
        upstream_calls[0] += 1
        await gate.wait()
        if fail_mode[0]:
            return _make_httpx_response_double(
                200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": "429 rate limit"}}
            )
        sc = {
            "results": [{"doc_id": "ae_tr_1", "title": "NVDA Q3 FY26 Earnings Call", "publish_date": "2026-11-20"}],
            "returned": 1,
        }
        return _make_httpx_response_double(
            200,
            {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": json.dumps(sc)}], "structuredContent": sc, "isError": False}},
        )

    ae = AlphaEngineConnector(
        cache_db=tmp_path / "ae_tr.sqlite3",
        usage_file=tmp_path / "ae_tr_u.json",
        alphaengine_usage_file=tmp_path / "ae_tr_u.jsonl",
        query_log_dir=tmp_path / "ae_tr_q",
        ownership_file=ownership_file,
        http_client_factory=lambda **_kw: _make_httpx_async_client_double(_ae_post),
    )
    ae.initialize_from_ownership()
    try:
        # Singleflight: two concurrent identical transcript calls -> only 1 upstream call!
        gate.clear()
        t_args = {"ticker": "NVDA", "query": "NVDA", "start": "2026-11-01", "end": "2026-11-28"}
        task1 = asyncio.create_task(ae.call_tool("transcript", t_args, active_caps=frozenset({CapabilityId.ALPHAENGINE}), caller_key="thread:th-nvda-1"))
        task2 = asyncio.create_task(ae.call_tool("transcript", t_args, active_caps=frozenset({CapabilityId.ALPHAENGINE}), caller_key="thread:th-nvda-1"))
        await asyncio.sleep(0.05)
        gate.set()
        r1, r2 = await asyncio.gather(task1, task2)
        assert r1["ok"] is True and r2["ok"] is True
        assert upstream_calls[0] == 1

        # Cache hit on 3rd identical transcript call in the same thread -> still 1 upstream call + soft reminder attached!
        r3 = await ae.call_tool("transcript", t_args, active_caps=frozenset({CapabilityId.ALPHAENGINE}), caller_key="thread:th-nvda-1")
        assert r3["ok"] is True
        assert (r3.get("_bridge_cache") or {}).get("status") == "hit"
        assert upstream_calls[0] == 1
        assert "advice" in r3

        # Circuit breaker trips on rate-limit error & subsequent call falls back or reports breaker_open
        fail_mode[0] = True
        r_err = await ae.call_tool(
            "transcript",
            {"ticker": "AMD", "query": "AMD", "start": "2026-11-01", "end": "2026-11-28"},
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
            caller_key="thread:th-nvda-1",
        )
        assert r_err["ok"] is False
        assert ae.breaker.is_open() is True
    finally:
        ae.release_owner_lock()

    # 2. MarketRegimeConnector vs legacy bridge trading-day parity (US holiday, CN holiday, weekend A-share T-1)
    sent_json = tmp_path / "signals.json"
    crowd_json = tmp_path / "crowding.json"
    lev_json = tmp_path / "leverage.json"
    lev_csv = tmp_path / "unwind.csv"

    bridge = _make_bridge(tmp_path)
    bridge.cfg.sentiment_signals_json = sent_json
    bridge.cfg.index_crowding_json = crowd_json
    bridge.cfg.cn_leverage_status_json = lev_json
    bridge.cfg.cn_leverage_unwind_csv = lev_csv

    test_cases = [
        # (ref_date, sig_date, cn_date, description)
        (date(2026, 11, 26), "2026-11-25", "2026-11-25", "US Thanksgiving holiday"),
        (date(2026, 10, 2), "2026-10-02", "2026-09-29", "CN National Day holiday"),
        (date(2026, 11, 28), "2026-11-27", "2026-11-26", "Saturday A-share T-1 is Thu 2026-11-26"),
        (date(2026, 11, 29), "2026-11-27", "2026-11-25", "Sunday A-share T-1 stale when 2026-11-25"),
    ]
    for ref_d, sig_d, cn_d, desc in test_cases:
        sent_json.write_text(
            json.dumps(
                {
                    "date": sig_d,
                    "generated_at": f"{sig_d}T21:30:00Z",
                    "as_of": {"cn_crowding": cn_d, "cn_margin": cn_d, "us": sig_d},
                    "warnings": ["check /Users/everflow/private/data.csv lag"],
                    "us_market": {
                        "topbottom": {
                            "top_framework": {
                                "stage": "neutral",
                                "active": False,
                                "summary": "ok",
                                "window_remaining_td": 0,
                                "put_hedge": {"recommended": False, "score": 1.2},
                                "cycles": [{"id": 1}],
                                "warnings": ["top-warn"],
                            },
                            "bottom_framework": {
                                "stage": "neutral",
                                "active": False,
                                "summary": "ok",
                                "window_remaining_td": 3,
                                "signals": [{"id": 2}],
                            },
                        },
                        "momentum": {"reading": "balanced", "gscbhmom": 0.42},
                        "ndx_spw": {"rsi14": 54.3},
                    },
                    "cn_a": {"reading": "warm", "margin_rsi14": 61.5},
                    "hk": {"reading": "neutral", "ah_rsi30": 48.2},
                    "asia": {"reading": "constructive"},
                }
            ),
            encoding="utf-8",
        )
        crowd_json.write_text(
            json.dumps(
                {
                    "trade_date": cn_d,
                    "index_count": 2,
                    "rows": [
                        {
                            "index_name": "CSI300",
                            "index_code": "000300.SH",
                            "category": "Broad",
                            "category_code": "broad",
                            "crowding_percentile": 65.0,
                            "history_1y": [10, 20, 30],
                        },
                        {
                            "index_name": "CSI500",
                            "index_code": "000905.SH",
                            "category": "MidCap",
                            "category_code": "mid",
                            "crowding_percentile": 82.5,
                            "history_1y": [40, 50, 60],
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        lev_json.write_text(
            json.dumps(
                {
                    "margin": {"status": "ok", "updated": f"{cn_d}T16:00:00+08:00"},
                    "quant_unwind": {
                        "status": "degraded",
                        "updated": f"{cn_d}T16:05:00+08:00",
                        "detail": "stale /tmp/cache/unwind.csv",
                    },
                }
            ),
            encoding="utf-8",
        )
        lev_csv.write_text(
            (
                "date,unwind_pressure_score,unwind_direction,regime,gross_leverage_score,neutral_crowding_score,crowding_score\n"
                "2026-09-20,15.0,neutral,normal,42.1,50.0,61.0\n"
                "2026-09-21,18.0,neutral,normal,43.0,51.2,62.5\n"
                "2026-09-22,20.0,neutral,normal,44.5,52.0,63.0\n"
                "2026-09-23,22.0,up,elevated,48.2,55.5,68.0\n"
                "2026-09-24,25.0,up,elevated,50.1,57.0,70.2\n"
                f"{cn_d},28.5,up,elevated,52.3,58.4,72.1\n"
            ),
            encoding="utf-8",
        )

        mr = MarketRegimeConnector(
            data_root=tmp_path,
            environ={
                "DALTON_SENTIMENT_SIGNALS_JSON": str(sent_json),
                "DALTON_INDEX_CROWDING_JSON": str(crowd_json),
                "DALTON_CN_LEVERAGE_STATUS_JSON": str(lev_json),
                "DALTON_CN_LEVERAGE_UNWIND_CSV": str(lev_csv),
            },
            reference_date_fn=lambda d=ref_d: d,
        )
        bridge._reference_date = lambda d=ref_d: d  # type: ignore[method-assign]
        for op, op_args in (
            ("snapshot", {}),
            ("us_topbottom", {}),
            ("crowding", {"top": 1, "order": "high"}),
            ("cn_leverage", {}),
        ):
            new_res = await mr.call_tool(op, op_args, active_caps=frozenset({CapabilityId.DATA_JOBS}))
            old_res = bridge._build_market_regime_sync({"operation": op, **op_args})
            assert new_res["ok"] is True and old_res["ok"] is True, desc
            # Compare COMPLETE business output dict (all keys except connector-added `_sources`)
            new_business = {k: v for k, v in new_res.items() if k != "_sources"}
            assert new_business == old_res, f"full output mismatch for {desc} op={op}"
            assert "/Users/everflow" not in json.dumps(new_business, ensure_ascii=False)
            assert "/tmp/cache" not in json.dumps(new_business, ensure_ascii=False)


def test_item14_real_core_release_package_export_and_public_scan(tmp_path: Path) -> None:
    export_dir = tmp_path / "core_export"
    proc = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts" / "standalone" / "package_release.sh"), "--ref", "HEAD", "--output", str(export_dir)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"package_release.sh failed: {proc.stdout}\n{proc.stderr}"
    assert (export_dir / "plugins" / "dalton_discord_history").is_dir()
    assert (export_dir / "plugins" / "dalton_sec").is_dir()
    assert (export_dir / "plugins" / "dalton_macro").is_dir()
    assert (export_dir / "plugins" / "dalton_company_wiki").is_dir()
    assert (export_dir / "plugins" / "dalton_research_all").is_dir()
    assert not (export_dir / "scripts" / "dalton" / "researchdata_bridge.py").exists()
    assert not (export_dir / "scripts" / "dalton" / "research_runtime" / "host_connectors").exists()

    report = core_pkg_check_mod.check_core_release_package(
        repo_root=REPO_ROOT,
        export_dir=export_dir,
    )
    assert report.ok is True, f"Core release package check failed: {report}"
    assert report.public_source_hits == []
    assert report.forbidden_paths_present == []
    assert report.whole_export_commercial_hits == []
    assert report.whole_export_forbidden_regex_hits == []
