"""Sandbox MCP clients carry the research host read-only token, and only that header."""

from __future__ import annotations

import ast
import json
from types import SimpleNamespace

import pytest




def test_item3_research_host_builtin_http_carries_bearer_header_to_sandbox_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness.config.core import MCPServerConfig
    from harness.core.sandbox import assets as assets_mod
    from harness.core.tool_generator import ToolFunctionGenerator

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
    from harness.core.tool_generator import _sandbox_research_host_headers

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


def test_cnhk_probe_uses_research_host_never_legacy_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    """CN/HK probe uses DALTON_RESEARCH_HOST_URL and fails closed when unset (no legacy :8960 fallback)."""
    from unittest.mock import create_autospec

    from src.dalton.autonomy.probes import cnhk
    from src.dalton import settings as dalton_settings

    monkeypatch.setenv("DALTON_BRIDGE_MCP_URL", "http://127.0.0.1:8960/mcp/tok")
    monkeypatch.setenv("DALTON_RESEARCHDATA_URL", "http://host.docker.internal:8960/mcp/tok")
    monkeypatch.delenv("DALTON_RESEARCH_HOST_URL", raising=False)
    monkeypatch.delenv("DALTON_RESEARCH_HOST_BASE_URL", raising=False)
    rh_url_mock = create_autospec(dalton_settings.get_dalton_research_host_base_url, return_value="")
    monkeypatch.setattr(dalton_settings, "get_dalton_research_host_base_url", rh_url_mock)
    mode, url, tok = cnhk._resolve_cnhk_probe_transport()
    assert (mode, url, tok) == ("disabled", "", "")

    rh_url_mock.return_value = "http://host.docker.internal:8951"
    monkeypatch.setattr(
        dalton_settings,
        "get_dalton_research_host_token",
        create_autospec(dalton_settings.get_dalton_research_host_token, return_value="rh-tok"),
    )
    mode2, url2, tok2 = cnhk._resolve_cnhk_probe_transport()
    assert (mode2, url2, tok2) == ("research_host", "http://host.docker.internal:8951/mcp/cnhk", "rh-tok")
