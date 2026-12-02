"""Unit tests for read-only Bloomberg terminal export connector (`/mcp/bbg`, `CapabilityId.BBG`)."""

from __future__ import annotations

import importlib.util
import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sys
import types
from typing import Any

from fastapi.testclient import TestClient
import pytest

from src.config.core import clear_config_cache
from src.dalton.capabilities import (
    BUNDLED_PLUGIN_CAPABILITY_MAP,
    CAPABILITY_SPECS,
    EXTRA_ONLY_BUNDLED_PLUGINS,
    MCP_SERVER_CAPABILITY_MAP,
    CapabilityId,
    effective_capabilities,
    has_capability,
    is_bundled_plugin_enabled_by_capability,
    is_mcp_server_enabled_by_capability,
)
from src.dalton.data_map import builder as data_map_builder
from src.dalton.data_map import health as data_map_health
from src.dalton.provenance.declared_sources import expand_declared_sources
from src.dalton.research_host.app import ResearchHostConfig, create_app
from src.dalton.settings import get_dalton_config

REPO_ROOT = Path(__file__).resolve().parents[3]
RESEARCH_RUNTIME_DIR = REPO_ROOT / "scripts" / "dalton" / "research_runtime"
EXTRA_PLUGINS_DIR = RESEARCH_RUNTIME_DIR / "extra_plugins"
SENTIMENT_SCRIPTS_DIR = (
    REPO_ROOT / "scripts" / "dalton" / "data_assets" / "skills" / "sentiment-dashboard" / "scripts"
)

# Small sample CSV with raw duplicate security/field column headers + blank spacer columns
# matching real Bloomberg Excel exports (`GSPUCYDE Index` repeated, `Last Price` repeated).
SAMPLE_BBG_CSV = "\n".join(
    [
        "GSPUCYDE Index,Last Price,,GSPUCYDE Index,RSI 14D,,GSCBHMOM Index,RSI 30D,,HSAHP Index,Last Price,,HSAHP Index,RSI 30D",
        "Date,PX_LAST,,Date,RSI_14D,,Date,RSI_30D,,Date,PX_LAST,,Date,RSI_30D",
        "2026-11-28,1.08,,2026-11-28,48.5,,2026-11-28,55.0,,2026-11-28,138.2,,2026-11-28,44.1",
        "2026-12-01,1.12,,2026-12-01,53.2,,2026-12-01,61.4,,2026-12-01,140.5,,2026-12-01,49.8",
        "2026-12-02,1.15,,2026-12-02,56.0,,2026-12-02,63.1,,2026-12-02,141.0,,2026-12-02,51.2",
        "",
    ]
)

# Sample CSV using pandas-style `.1` deduplicated headers with no blank spacers.
SAMPLE_BBG_CSV_DEDUP = "\n".join(
    [
        "GSPUCYDE Index,Last Price,GSPUCYDE Index.1,RSI 14D,HSAHP Index,Last Price.1,HSAHP Index.1,RSI 30D.1",
        "2026-11-30,1.10,2026-11-30,50.1,2026-11-30,139.0,2026-11-30,47.5",
        "2026-12-01,1.12,2026-12-01,53.2,2026-12-01,140.5,2026-12-01,49.8",
        "",
    ]
)

MCP_TOKEN = "bbg-test-readonly-token"
ADMIN_TOKEN = "bbg-test-admin-token"


def _clean_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    app_env: str | None = None,
    dalton_profile: str | None = None,
) -> None:
    for var in (
        "APP_ENV",
        "DALTON_PROFILE",
        "DALTON_ENABLED",
        "DALTON_RESEARCH_HOST_URL",
        "DALTON_RESEARCH_HOST_BASE_URL",
        "DALTON_RESEARCH_HOST_TOKEN",
        "DALTON_RESEARCH_ADMIN_TOKEN",
        "DALTON_EXTRA_PLUGINS_DIR",
        "DALTON_BATCH4_CONNECTORS_ENABLED",
        "DALTON_BRIDGE_MCP_MODE",
        *(spec.env_var for spec in CAPABILITY_SPECS.values()),
    ):
        monkeypatch.delenv(var, raising=False)
    if app_env is not None:
        monkeypatch.setenv("APP_ENV", app_env)
    if dalton_profile is not None:
        monkeypatch.setenv("DALTON_PROFILE", dalton_profile)
    clear_config_cache()
    get_dalton_config.cache_clear()


def _make_host_client(
    tmp_path: Path,
    *,
    environ: dict[str, str] | None = None,
    capabilities_provider: Any = None,
) -> TestClient:
    cfg = ResearchHostConfig(
        data_root=tmp_path,
        mcp_token=MCP_TOKEN,
        admin_token=ADMIN_TOKEN,
        extra_modules=["host_connectors"],
        extra_python_paths=[str(RESEARCH_RUNTIME_DIR)],
        environ=dict(environ or {"APP_ENV": "dalton", "DALTON_ENABLED": "true"}),
    )
    app = create_app(cfg, capabilities_provider=capabilities_provider)
    return TestClient(app)


def _rpc_call(client: TestClient, tool_name: str, arguments: dict[str, Any] | None = None) -> Any:
    return client.post(
        "/mcp/bbg",
        headers={"Authorization": f"Bearer {MCP_TOKEN}"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments or {}},
        },
    )


def _parse_mcp_payload(resp: Any) -> dict[str, Any]:
    body = resp.json()
    text = body["result"]["content"][0]["text"]
    return json.loads(text)


def test_bbg_list_and_get_series_with_duplicate_columns_and_csv_format(
    tmp_path: Path,
) -> None:
    csv_path = tmp_path / "temp" / "bbg_data_latest.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    csv_path.write_text(SAMPLE_BBG_CSV, encoding="utf-8")
    # Pin file mtime to 2026-12-02T12:00:00Z so updated_at and stale_days are deterministic.
    ts = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    os.utime(csv_path, (ts, ts))

    client = _make_host_client(tmp_path)
    bbg_conn = client.app.state.runtime.registry.connectors["bbg"]
    bbg_conn._reference_date_fn = lambda: date(2026, 12, 2)

    # 1. tools/list exposes only read-only list_series & get_series
    tl_resp = client.post(
        "/mcp/bbg",
        headers={"Authorization": f"Bearer {MCP_TOKEN}"},
        json={"jsonrpc": "2.0", "id": 0, "method": "tools/list", "params": {}},
    )
    assert tl_resp.status_code == 200
    tool_names = [t["name"] for t in tl_resp.json()["result"]["tools"]]
    assert tool_names == ["list_series", "get_series"]

    # 2. list_series discovers all 5 paired series including duplicate code/field columns
    list_resp = _rpc_call(client, "list_series")
    assert list_resp.status_code == 200
    list_payload = _parse_mcp_payload(list_resp)
    assert list_payload["ok"] is True
    assert list_payload["status"] == "ok"
    assert list_payload["updated_at"] == "2026-12-02T12:00:00Z"
    assert list_payload["as_of"] == "2026-12-02"
    assert list_payload["stale_days"] == 0
    assert list_payload["stale"] is False
    assert list_payload["warnings"] == []
    assert list_payload["series_count"] == 5
    pairs = [(s["code"], s["field"], s["latest_date"], s["count"]) for s in list_payload["series"]]
    assert pairs == [
        ("GSPUCYDE Index", "Last Price", "2026-12-02", 3),
        ("GSPUCYDE Index", "RSI 14D", "2026-12-02", 3),
        ("GSCBHMOM Index", "RSI 30D", "2026-12-02", 3),
        ("HSAHP Index", "Last Price", "2026-12-02", 3),
        ("HSAHP Index", "RSI 30D", "2026-12-02", 3),
    ]
    # Host path and credentials must never leak into tool output
    raw_list_text = json.dumps(list_payload, ensure_ascii=False)
    assert str(tmp_path) not in raw_list_text
    assert MCP_TOKEN not in raw_list_text
    assert ADMIN_TOKEN not in raw_list_text

    # 3. get_series supports short ticker ("GSPUCYDE") + field + date range
    get_resp = _rpc_call(
        client,
        "get_series",
        {
            "codes": ["GSPUCYDE"],
            "fields": ["Last Price", "RSI 14D"],
            "start": "2026-12-01",
            "end": "2026-12-02",
        },
    )
    assert get_resp.status_code == 200
    get_payload = _parse_mcp_payload(get_resp)
    assert get_payload["ok"] is True
    assert get_payload["format"] == "json"
    assert get_payload["series_count"] == 2
    assert get_payload["series"][0]["code"] == "GSPUCYDE Index"
    assert get_payload["series"][0]["field"] == "Last Price"
    assert get_payload["series"][0]["points"] == [
        {"date": "2026-12-01", "value": 1.12},
        {"date": "2026-12-02", "value": 1.15},
    ]
    assert get_payload["series"][1]["field"] == "RSI 14D"
    assert get_payload["series"][1]["points"] == [
        {"date": "2026-12-01", "value": 53.2},
        {"date": "2026-12-02", "value": 56.0},
    ]
    assert str(tmp_path) not in json.dumps(get_payload, ensure_ascii=False)

    # 4. get_series(format="csv") returns paired-column CSV for selected series
    csv_resp = _rpc_call(
        client,
        "get_series",
        {
            "codes": ["GSPUCYDE Index"],
            "fields": ["Last Price", "RSI 14D"],
            "start": "2026-12-01",
            "format": "csv",
        },
    )
    assert csv_resp.status_code == 200
    csv_payload = _parse_mcp_payload(csv_resp)
    assert csv_payload["ok"] is True
    assert csv_payload["format"] == "csv"
    assert csv_payload["csv"].splitlines() == [
        "GSPUCYDE Index,Last Price,GSPUCYDE Index,RSI 14D",
        "2026-12-01,1.12,2026-12-01,53.2",
        "2026-12-02,1.15,2026-12-02,56.0",
    ]
    assert "points" not in csv_payload["series"][0]

    # 5. Provenance declared_sources whitelists `dalton_bbg`
    expanded = expand_declared_sources(
        "dalton_bbg",
        "get_series",
        json.dumps(get_payload, ensure_ascii=False),
        "tc-bbg-1",
    )
    assert len(expanded) == 2
    assert expanded[0].source_type == "market_data"
    assert expanded[0].identifier == "bbg:GSPUCYDE Index:Last Price"
    assert expanded[0].detail == "bloomberg_terminal_export_readonly"


def test_bbg_dedup_headers_and_shared_parser_with_sentiment_dashboard(
    tmp_path: Path,
) -> None:
    csv_path = tmp_path / "temp" / "bbg_data_latest.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    csv_path.write_text(SAMPLE_BBG_CSV_DEDUP, encoding="utf-8")

    # Connector reads `.1` headers cleanly
    client = _make_host_client(tmp_path)
    bbg_conn = client.app.state.runtime.registry.connectors["bbg"]
    bbg_conn._reference_date_fn = lambda: date(2026, 12, 2)
    payload = _parse_mcp_payload(_rpc_call(client, "list_series"))
    assert [(s["code"], s["field"]) for s in payload["series"]] == [
        ("GSPUCYDE Index", "Last Price"),
        ("GSPUCYDE Index", "RSI 14D"),
        ("HSAHP Index", "Last Price"),
        ("HSAHP Index", "RSI 30D"),
    ]

    # Sentiment dashboard's `parse_bbg` uses the same shared parser
    stub_names = (
        "openclaw_workspace",
        "us_bottom_framework",
        "us_bottom_environment_selftest",
        "us_top_framework",
        "us_top_framework_selftest",
        "gs_prime_positioning",
    )
    saved = {name: sys.modules.get(name) for name in stub_names}
    sys.path.insert(0, str(SENTIMENT_SCRIPTS_DIR))
    try:
        ws_mod = types.ModuleType("openclaw_workspace")
        ws_mod.workspace_root = lambda _src: REPO_ROOT
        sys.modules["openclaw_workspace"] = ws_mod
        for mod_name in stub_names[1:]:
            m = types.ModuleType(mod_name)
            for attr in (
                "BottomFrameworkConfig",
                "TopFrameworkConfig",
                "alert_projection_digest_lines",
                "alert_projection_lead",
                "bottom_environment_digest_line",
                "build_bottom_environment",
                "evaluate_bottom_framework",
                "projection_digest_lines",
                "bottom_environment_checks",
                "evaluate_top_framework",
                "top_digest_lines",
                "top_framework_checks",
                "evaluate_gs_prime_signals",
                "render_gs_prime_section",
                "update_gs_prime_store",
            ):
                setattr(m, attr, lambda *a, **kw: None)
            sys.modules[mod_name] = m
        spec = importlib.util.spec_from_file_location(
            "sentiment_dashboard_cli_bbg_shared_test",
            SENTIMENT_SCRIPTS_DIR / "sentiment_dashboard_cli.py",
        )
        assert spec is not None and spec.loader is not None
        cli_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cli_mod
        spec.loader.exec_module(cli_mod)
    finally:
        sys.path.remove(str(SENTIMENT_SCRIPTS_DIR))
        for name, old in saved.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old

    parsed = cli_mod.parse_bbg(csv_path)
    assert parsed["ok"] is True
    assert parsed["as_of"] == "2026-12-01"
    assert float(parsed["cyc_price"].iloc[-1]) == pytest.approx(1.12)
    assert float(parsed["cyc_rsi"].iloc[-1]) == pytest.approx(53.2)
    assert float(parsed["ah_price"].iloc[-1]) == pytest.approx(140.5)
    assert float(parsed["ah_rsi"].iloc[-1]) == pytest.approx(49.8)


def test_bbg_missing_and_stale_file_return_with_warnings(tmp_path: Path) -> None:
    client = _make_host_client(tmp_path)
    bbg_conn = client.app.state.runtime.registry.connectors["bbg"]
    bbg_conn._reference_date_fn = lambda: date(2026, 12, 10)

    # 1. Missing CSV returns ok=True with warning and no host path leak
    miss_list = _parse_mcp_payload(_rpc_call(client, "list_series"))
    assert miss_list["ok"] is True
    assert miss_list["status"] == "source_missing"
    assert miss_list["series"] == []
    assert miss_list["stale"] is True
    assert miss_list["warnings"]
    assert str(tmp_path) not in json.dumps(miss_list, ensure_ascii=False)

    miss_csv = _parse_mcp_payload(_rpc_call(client, "get_series", {"codes": ["GSPUCYDE"], "format": "csv"}))
    assert miss_csv["ok"] is True
    assert miss_csv["csv"] == ""
    assert miss_csv["warnings"]

    # 2. Stale CSV (> 4 days old) returns data AND stale warning
    csv_path = tmp_path / "temp" / "bbg_data_latest.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    csv_path.write_text(SAMPLE_BBG_CSV, encoding="utf-8")
    stale_ts = (datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc) - timedelta(days=8)).timestamp()
    os.utime(csv_path, (stale_ts, stale_ts))

    stale_list = _parse_mcp_payload(_rpc_call(client, "list_series"))
    assert stale_list["ok"] is True
    assert stale_list["status"] == "ok"
    assert stale_list["stale"] is True
    assert stale_list["stale_days"] == 8
    assert stale_list["series_count"] == 5
    assert any("超过 4 天" in w for w in stale_list["warnings"])

    stale_get = _parse_mcp_payload(_rpc_call(client, "get_series", {"codes": ["GSPUCYDE"], "fields": ["Last Price"]}))
    assert stale_get["ok"] is True
    assert stale_get["stale"] is True
    assert stale_get["stale_days"] == 8
    assert len(stale_get["series"][0]["points"]) == 3
    assert any("超过 4 天" in w for w in stale_get["warnings"])


def test_bbg_capability_disabled_returns_403(tmp_path: Path) -> None:
    csv_path = tmp_path / "temp" / "bbg_data_latest.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    csv_path.write_text(SAMPLE_BBG_CSV, encoding="utf-8")

    # 1. Capability disabled at startup -> connector not registered -> HTTP 403
    client_off = _make_host_client(
        tmp_path,
        environ={"APP_ENV": "dalton", "DALTON_ENABLED": "true", "DALTON_CAP_BBG": "false"},
    )
    assert "bbg" not in client_off.app.state.runtime.registry.connectors
    resp_off = _rpc_call(client_off, "list_series")
    assert resp_off.status_code == 403
    assert resp_off.json()["error_code"] == "capability_disabled"

    # 2. Capability dynamically disabled after registration -> HTTP 403
    caps_box = {"caps": frozenset({CapabilityId.BBG})}
    client_dyn = _make_host_client(
        tmp_path,
        capabilities_provider=lambda: caps_box["caps"],
    )
    assert _rpc_call(client_dyn, "list_series").status_code == 200
    caps_box["caps"] = frozenset()
    resp_dyn = _rpc_call(client_dyn, "list_series")
    assert resp_dyn.status_code == 403
    assert resp_dyn.json()["error_code"] == "capability_disabled"


def test_bbg_core_default_off_everflow_default_on_plugin_and_data_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Core profile: CapabilityId.BBG defaults off; plugin, MCP server, and data map exclude it
    _clean_env(monkeypatch, app_env="core")
    assert has_capability(CapabilityId.BBG) is False
    assert CapabilityId.BBG not in effective_capabilities()
    assert is_mcp_server_enabled_by_capability("dalton_bbg") is False
    assert is_bundled_plugin_enabled_by_capability("dalton-bbg") is False
    core_md = data_map_builder.render_static_data_map_markdown(team_memory_enabled=False)
    assert "`bbg`" not in core_md
    assert "彭博" not in core_md

    # 2. Everflow profile: CapabilityId.BBG defaults on; data map marks "彭博终端导出、只读"
    _clean_env(monkeypatch, app_env="dalton")
    assert has_capability(CapabilityId.BBG) is True
    assert "dalton-bbg" in EXTRA_ONLY_BUNDLED_PLUGINS
    assert BUNDLED_PLUGIN_CAPABILITY_MAP["dalton-bbg"] is CapabilityId.BBG
    assert MCP_SERVER_CAPABILITY_MAP["dalton_bbg"] is CapabilityId.BBG
    ef_md = data_map_builder.render_static_data_map_markdown(team_memory_enabled=False)
    assert "`bbg`" in ef_md
    assert "彭博终端导出、只读" in ef_md

    # 3. With DALTON_RESEARCH_HOST_URL + DALTON_EXTRA_PLUGINS_DIR, plugin loads dalton_bbg with readonly token
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://host.docker.internal:8951")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", "readonly-token-xyz")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))
    assert is_mcp_server_enabled_by_capability("dalton_bbg") is True
    assert is_bundled_plugin_enabled_by_capability("dalton-bbg") is True
    assert data_map_health.resolve_route_probe_target("bbg") == "research_host"
    assert data_map_health.resolve_research_host_probe_call(
        "bbg", {"route": "bbg", "operation": "list_series"}
    ) == ("bbg", "list_series", {})

    plugin_doc = json.loads((EXTRA_PLUGINS_DIR / "dalton-bbg" / "plugin.json").read_text(encoding="utf-8"))
    mcp_doc = json.loads((EXTRA_PLUGINS_DIR / "dalton-bbg" / "mcp.json").read_text(encoding="utf-8"))
    assert plugin_doc["name"] == "dalton-bbg"
    assert mcp_doc["mcpServers"]["dalton_bbg"]["url"] == "${DALTON_RESEARCH_HOST_URL}/mcp/bbg"
    assert mcp_doc["mcpServers"]["dalton_bbg"]["headers"] == {
        "Authorization": "Bearer ${DALTON_RESEARCH_HOST_TOKEN}"
    }
