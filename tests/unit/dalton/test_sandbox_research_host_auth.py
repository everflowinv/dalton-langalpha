"""Regression tests for lane 167 PDD modeling v2 acceptance fixes (items 1-3)."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
MODEL_SCRIPTS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"
if str(MODEL_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(MODEL_SCRIPTS_DIR))



def test_item3_research_host_builtin_http_carries_bearer_header_to_sandbox_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ptc_agent.config.core import MCPServerConfig
    from ptc_agent.core.sandbox import assets as assets_mod
    from ptc_agent.core.tool_generator import ToolFunctionGenerator

    rh_token = "rh-sandbox-token-item3-999"
    admin_token = "rh-admin-secret-never-ship-888"
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", rh_token)
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", admin_token)

    federated = MCPServerConfig(
        name="dalton_research_all",
        transport="http",
        url="http://host.docker.internal:8951/mcp/federated",
        headers={"Authorization": f"Bearer {rh_token}"},
    )
    estimates = MCPServerConfig(
        name="dalton_estimates",
        transport="http",
        url="http://host.docker.internal:8951/mcp/estimates",
        headers={"Authorization": "Bearer ${DALTON_RESEARCH_HOST_TOKEN}"},
    )
    data_srv = MCPServerConfig(
        name="data_srv",
        transport="http",
        url="https://data.example/mcp",
        auth="data_token",
        headers={"Authorization": "Bearer host-only-discovery"},
    )
    leaking_admin = MCPServerConfig(
        name="bad_admin_srv",
        transport="http",
        url="http://host.docker.internal:8951/mcp/federated",
        headers={"Authorization": f"Bearer {admin_token}"},
    )

    gen = ToolFunctionGenerator()
    cfg = gen.generate_client_config([federated, estimates, data_srv, leaking_admin])

    assert cfg["servers"]["dalton_research_all"]["headers"] == {"Authorization": f"Bearer {rh_token}"}
    assert cfg["servers"]["dalton_estimates"]["headers"] == {
        "Authorization": f"Bearer {rh_token}"
    }
    # data_token built-in still NEVER ships host headers
    assert "headers" not in cfg["servers"]["data_srv"]
    # management/admin token is still stripped and server marked unavailable
    assert admin_token not in json.dumps(cfg)
    assert cfg["servers"]["bad_admin_srv"]["enabled"] is False

    # Execute generated sandbox runtime and verify _resolve_http sends Authorization header
    code = gen.generate_mcp_client_code([federated, estimates])
    ast.parse(code)
    ns: dict = {}
    exec(compile(code, "gen_mcp_client", "exec"), ns)  # noqa: S102

    url_fed, hdrs_fed = ns["_resolve_http"](ns["_SERVER_CONFIGS"]["dalton_research_all"])
    assert url_fed == "http://host.docker.internal:8951/mcp/federated"
    assert hdrs_fed == {"Authorization": f"Bearer {rh_token}"}

    url_est, hdrs_est = ns["_resolve_http"](ns["_SERVER_CONFIGS"]["dalton_estimates"])
    assert url_est == "http://host.docker.internal:8951/mcp/estimates"
    assert hdrs_est == {"Authorization": f"Bearer {rh_token}"}

    # Warm-sandbox remote config hash changes when token rotates without leaking raw token
    sb1 = SimpleNamespace(_builtin_servers=lambda: [federated])
    federated_rot = federated.model_copy(update={"headers": {"Authorization": "Bearer rotated-token-2"}})
    sb2 = SimpleNamespace(_builtin_servers=lambda: [federated_rot])
    h1 = assets_mod._compute_builtin_remote_config_hash(sb1)
    h2 = assets_mod._compute_builtin_remote_config_hash(sb2)
    assert h1 != h2
    assert rh_token not in h1


def test_only_research_host_sandbox_token_ships_to_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """Vendor keys and bridge tokens on built-in HTTP servers stay host-side."""
    from ptc_agent.core.tool_generator import _sandbox_research_host_headers

    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", "rh-sandbox-readonly-token")
    assert _sandbox_research_host_headers({"Authorization": "Bearer rh-sandbox-readonly-token"}) == {
        "Authorization": "Bearer rh-sandbox-readonly-token"
    }
    assert _sandbox_research_host_headers({"Authorization": "Bearer ${DALTON_RESEARCH_HOST_TOKEN}"}) == {
        "Authorization": "Bearer rh-sandbox-readonly-token"
    }
    assert _sandbox_research_host_headers({"Authorization": "Bearer fc-vendor-api-key"}) == {}
    assert _sandbox_research_host_headers({"Authorization": "Bearer ${FIRECRAWL_API_KEY}"}) == {}
    assert _sandbox_research_host_headers({"Authorization": "Bearer ${DALTON_BRIDGE_TOKEN}"}) == {}
    monkeypatch.delenv("DALTON_RESEARCH_HOST_TOKEN")
    assert _sandbox_research_host_headers({"Authorization": "Bearer rh-sandbox-readonly-token"}) == {}
    assert _sandbox_research_host_headers({"Authorization": "Bearer ${DALTON_RESEARCH_HOST_TOKEN}"}) == {}


def test_cnhk_probe_uses_configured_bridge_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without DALTON_BRIDGE_MCP_URL the probe reuses DALTON_RESEARCHDATA_URL, not 127.0.0.1."""
    from src.dalton.autonomy.probes import cnhk

    monkeypatch.delenv("DALTON_BRIDGE_MCP_URL", raising=False)
    monkeypatch.setattr(
        "src.dalton.settings.get_dalton_researchdata_url",
        lambda: "http://host.docker.internal:8960/mcp/tok",
    )
    monkeypatch.setattr(cnhk, "has_capability", lambda _cap: True, raising=False)
    monkeypatch.setattr(cnhk, "resolve_connector_cutover_state", lambda *a, **k: "b3b_steady", raising=False)
    mode, url, _ = cnhk._resolve_cnhk_probe_transport()
    assert (mode, url) == ("bridge", "http://host.docker.internal:8960/mcp/tok")
