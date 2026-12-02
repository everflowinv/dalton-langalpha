"""Unit tests for generic `plugin.json` -> `extensions["ai.dalton"]` extra research plugin mounts."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from src.dalton.capabilities import (
    CapabilityId,
    capabilities_fingerprint,
    effective_capabilities,
    is_bundled_plugin_enabled_by_capability,
    is_mcp_server_enabled_by_capability,
    is_research_host_connector_enabled_by_cutover,
    is_research_source_enabled,
)
from src.dalton.content_assembly import decide_topic_research_internal_memory
from src.dalton.data_map import builder as data_map_builder
from src.dalton.data_map import health as data_map_health
from src.dalton.plugin_loader import (
    extra_data_map_specs,
    extra_image_source_ids,
    extra_internal_library_servers,
    extra_research_connector_specs,
    extra_trusted_provenance_servers,
    load_extra_plugin_dalton_specs,
)
from src.dalton.provenance.declared_sources import expand_declared_sources
from src.dalton.research_host.connector_registry import ConnectorRegistry
from src.dalton.research_host.federated import FederatedResearchConnector
from src.dalton.research_host.wiki_store import OpenWikiStore

REPO_ROOT = Path(__file__).resolve().parents[3]
RESEARCH_IMAGES_SCRIPT = REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "scripts" / "research_images.py"


def _write_acme_plugin(
    extra_root: Path,
    *,
    dir_name: str = "acme-notes",
    plugin_name: str = "acme-notes",
    enabled_env: str = "DALTON_PLUGIN_ACME_NOTES_ENABLED",
    connector_tier: str = "research_host",
    core_default: bool = False,
    everflow_default: bool = True,
    route_id: str = "acme-notes",
    server_name: str = "dalton_acme_notes",
    role: str = "internal_library",
    prefixes: list[str] | None = None,
    probe_operation: str = "list",
    image_source: bool = True,
    include_in_all: bool = True,
) -> Path:
    plugin_dir = extra_root / dir_name
    plugin_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": plugin_name,
        "version": "0.1.0",
        "description": "Fictional notes archive connector for mount tests.",
        "extensions": {
            "ai.langalpha": {
                "servers": {
                    server_name: {
                        "description": "Acme notes local archive (`search`, `read`, `list`).",
                        "tool_exposure_mode": "summary",
                        "instruction": "Use search/list/read for acme notes.",
                    }
                }
            },
            "ai.dalton": {
                "enabled_env": enabled_env,
                "connector_tier": connector_tier,
                "core_default": core_default,
                "everflow_default": everflow_default,
                "trusted_provenance_servers": [server_name],
                "research_connector": {
                    "route_id": route_id,
                    "server_name": server_name,
                    "role": role,
                    "prefixes": prefixes if prefixes is not None else ["acme"],
                    "probe_operation": probe_operation,
                    "image_source": image_source,
                },
                "data_map": {
                    "id": route_id,
                    "category": "research",
                    "title": "Acme Notes",
                    "rules": "先search再read",
                    "description": "Fictional internal notes archive for testing.",
                    "include_in_all": include_in_all,
                },
            },
        },
    }
    (plugin_dir / "plugin.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    mcp_doc = {
        "mcpServers": {
            server_name: {
                "type": "http",
                "url": "${DALTON_RESEARCH_HOST_URL}/mcp/" + route_id,
            }
        }
    }
    (plugin_dir / "mcp.json").write_text(json.dumps(mcp_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return plugin_dir


def _reset_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "APP_ENV",
        "DALTON_PROFILE",
        "DALTON_ENABLED",
        "DALTON_EXTRA_PLUGINS_DIR",
        "DALTON_RESEARCH_HOST_URL",
        "DALTON_RESEARCH_HOST_BASE_URL",
        "DALTON_BATCH4_CONNECTORS_ENABLED",
        "DALTON_BRIDGE_MCP_MODE",
        "DALTON_PLUGIN_ACME_NOTES_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)


def _load_research_images_module() -> Any:
    spec = importlib.util.spec_from_file_location("test_research_images_mount", RESEARCH_IMAGES_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestExtraPluginEnablementAndCapabilities:
    def test_unmounted_extra_plugins_is_noop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _reset_env(monkeypatch)
        monkeypatch.setenv("APP_ENV", "dalton")

        assert load_extra_plugin_dalton_specs() == ()
        assert extra_trusted_provenance_servers() == frozenset()
        assert extra_internal_library_servers() == ()
        assert extra_research_connector_specs() == ()
        assert extra_data_map_specs() == ()
        assert extra_image_source_ids() == frozenset()
        assert is_research_source_enabled("acme-notes") is False

    def test_everflow_and_core_gating_and_fingerprint(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _reset_env(monkeypatch)
        monkeypatch.setenv("APP_ENV", "dalton")
        baseline_fp = capabilities_fingerprint()

        extra_root = tmp_path / "extra_plugins"
        _write_acme_plugin(extra_root)
        # Also place an unrelated plugin without ai.dalton and a malformed plugin to verify tolerance.
        plain_dir = extra_root / "plain-bundle"
        plain_dir.mkdir(parents=True)
        (plain_dir / "plugin.json").write_text('{"name": "plain-bundle"}', encoding="utf-8")
        broken_dir = extra_root / "broken-bundle"
        broken_dir.mkdir(parents=True)
        (broken_dir / "plugin.json").write_text("{not-json", encoding="utf-8")

        monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(extra_root))

        specs = load_extra_plugin_dalton_specs()
        assert len(specs) == 1
        assert specs[0].plugin_name == "acme-notes"
        assert specs[0].research_connector is not None
        assert specs[0].research_connector.prefixes == ("acme",)

        # 1. Pre-cutover Everflow (no DALTON_RESEARCH_HOST_URL): research_host tier plugin stays off.
        assert is_bundled_plugin_enabled_by_capability("acme-notes") is False
        assert is_bundled_plugin_enabled_by_capability("acme_notes") is False
        assert is_mcp_server_enabled_by_capability("dalton_acme_notes") is False
        assert is_research_source_enabled("acme-notes") is False
        assert is_research_host_connector_enabled_by_cutover("acme-notes") is False
        assert capabilities_fingerprint() == baseline_fp

        # 2. Everflow with research-host enabled: plugin defaults on and updates fingerprint.
        monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
        assert is_bundled_plugin_enabled_by_capability("acme-notes") is True
        assert is_mcp_server_enabled_by_capability("dalton_acme_notes") is True
        assert is_research_source_enabled("acme-notes") is True
        assert is_research_host_connector_enabled_by_cutover("acme-notes") is True
        enabled_fp = capabilities_fingerprint()
        assert enabled_fp != baseline_fp

        # 3. Explicit disable in Everflow restores baseline fingerprint.
        monkeypatch.setenv("DALTON_PLUGIN_ACME_NOTES_ENABLED", "0")
        assert is_bundled_plugin_enabled_by_capability("acme-notes") is False
        assert is_mcp_server_enabled_by_capability("dalton_acme_notes") is False
        assert is_research_source_enabled("acme-notes") is False
        assert is_research_host_connector_enabled_by_cutover("acme-notes") is False
        assert capabilities_fingerprint() == baseline_fp

        # 4. Cutover conflict forces fail-closed even when enabled_env=1.
        monkeypatch.setenv("DALTON_PLUGIN_ACME_NOTES_ENABLED", "1")
        monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
        monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "full")
        assert is_bundled_plugin_enabled_by_capability("acme-notes") is False
        assert is_mcp_server_enabled_by_capability("dalton_acme_notes") is False
        monkeypatch.delenv("DALTON_BATCH4_CONNECTORS_ENABLED", raising=False)
        monkeypatch.delenv("DALTON_BRIDGE_MCP_MODE", raising=False)

        # 5. Core profile: core_default=False keeps plugin off unless explicitly enabled.
        monkeypatch.setenv("APP_ENV", "core")
        monkeypatch.delenv("DALTON_RESEARCH_HOST_URL", raising=False)
        monkeypatch.delenv("DALTON_PLUGIN_ACME_NOTES_ENABLED", raising=False)
        core_baseline_fp = capabilities_fingerprint()
        assert is_bundled_plugin_enabled_by_capability("acme-notes") is False
        assert is_mcp_server_enabled_by_capability("dalton_acme_notes") is False
        assert is_research_source_enabled("acme-notes") is False

        monkeypatch.setenv("DALTON_PLUGIN_ACME_NOTES_ENABLED", "1")
        assert is_bundled_plugin_enabled_by_capability("acme-notes") is True
        assert is_mcp_server_enabled_by_capability("dalton_acme_notes") is True
        assert is_research_source_enabled("acme-notes") is True
        assert capabilities_fingerprint() != core_baseline_fp

        # Unrecognized boolean fails closed.
        monkeypatch.setenv("DALTON_PLUGIN_ACME_NOTES_ENABLED", "maybe")
        assert is_bundled_plugin_enabled_by_capability("acme-notes") is False


class TestExtraPluginProvenanceAndContentAssembly:
    def test_declared_sources_trusts_enabled_extra_server_only(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _reset_env(monkeypatch)
        extra_root = tmp_path / "extra_plugins"
        _write_acme_plugin(extra_root)
        monkeypatch.setenv("APP_ENV", "core")
        monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(extra_root))

        payload = json.dumps(
            {
                "ok": True,
                "_sources": [
                    {
                        "source_type": "research_doc",
                        "identity": "news",
                        "identifier": "acme:doc-42",
                        "document_id": "acme:doc-42",
                        "title": "Acme Quarterly Note",
                        "publisher": "Acme Desk",
                        "as_of": "2026-11-28",
                    }
                ],
            }
        )

        # Disabled in Core by default -> rejected.
        assert expand_declared_sources("dalton_acme_notes", "search", payload) == []

        # Enabled -> expanded into ProvenanceSource.
        monkeypatch.setenv("DALTON_PLUGIN_ACME_NOTES_ENABLED", "1")
        sources = expand_declared_sources("dalton_acme_notes", "search", payload, tool_call_id="tc-1")
        assert len(sources) == 1
        assert sources[0].identifier == "acme:doc-42"
        assert sources[0].source_type == "research_doc"
        assert sources[0].detail == "news"
        assert sources[0].provider == "dalton_acme_notes:Acme Desk"

    def test_content_assembly_internal_memory_decision(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _reset_env(monkeypatch)
        extra_root = tmp_path / "extra_plugins"
        _write_acme_plugin(extra_root)
        monkeypatch.setenv("APP_ENV", "core")
        monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(extra_root))

        discovered_direct = {
            "dalton_acme_notes": {"enabled": True, "tools": ["search", "read", "list"]},
        }
        discovered_fed = {
            "dalton_research_all": {"enabled": True, "tools": ["search", "read", "list"]},
        }

        # With plugin disabled and no built-in internal library caps -> skip.
        assert decide_topic_research_internal_memory(discovered_direct, frozenset()) == {
            "run": False,
            "mode": "skip",
            "discovery_status": "ok",
        }

        # With plugin enabled -> direct and federated both recognized.
        monkeypatch.setenv("DALTON_PLUGIN_ACME_NOTES_ENABLED", "1")
        assert decide_topic_research_internal_memory(discovered_direct, frozenset()) == {
            "run": True,
            "mode": "direct",
            "discovery_status": "ok",
        }
        assert decide_topic_research_internal_memory(discovered_fed, frozenset()) == {
            "run": True,
            "mode": "federated",
            "discovery_status": "ok",
        }


class TestExtraPluginDataMapAndHealth:
    def test_data_map_merges_and_formats_all_route(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _reset_env(monkeypatch)
        extra_root = tmp_path / "extra_plugins"
        _write_acme_plugin(extra_root)
        monkeypatch.setenv("APP_ENV", "core")
        monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(extra_root))

        # Disabled in Core -> absent from data map.
        core_caps = effective_capabilities()
        routes_off = data_map_builder.merge_catalog_routes(catalog_routes=None, capabilities=core_caps)
        assert all(r["id"] != "acme-notes" for r in routes_off)

        # Enabled in Core -> appears in routes, rendered markdown with server name, and `all` description.
        monkeypatch.setenv("DALTON_PLUGIN_ACME_NOTES_ENABLED", "1")
        routes_on = data_map_builder.merge_catalog_routes(catalog_routes=None, capabilities=core_caps)
        acme_row = next((r for r in routes_on if r["id"] == "acme-notes"), None)
        assert acme_row is not None
        assert acme_row["title"] == "Acme Notes"
        assert acme_row["server_name"] == "dalton_acme_notes"

        md = data_map_builder.render_data_map_markdown(
            catalog_routes=None,
            health_map={"acme-notes": {"status": "available"}},
            capabilities=core_caps,
        )
        assert "`acme-notes`[research/Acme Notes|可用|`dalton_acme_notes`]:Fictional internal notes archive for testing.(先search再read)" in md
        assert "company-wiki+acme-notes" in md
        assert "公司资料库/Acme Notes联搜" in md

        # Everflow full capabilities + research-host enabled -> full `all` copy also includes Acme Notes.
        monkeypatch.setenv("APP_ENV", "dalton")
        monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
        ef_caps = effective_capabilities()
        ef_routes = data_map_builder.merge_catalog_routes(catalog_routes=None, capabilities=ef_caps)
        all_row = next(r for r in ef_routes if r["id"] == "all")
        assert "+acme-notes" in all_row["rules"]
        assert "Acme Notes联搜" in all_row["description"]

    def test_health_probe_targets_research_host_and_extracts_publish_date(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _reset_env(monkeypatch)
        extra_root = tmp_path / "extra_plugins"
        _write_acme_plugin(extra_root)
        monkeypatch.setenv("APP_ENV", "core")
        monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(extra_root))
        monkeypatch.setenv("DALTON_PLUGIN_ACME_NOTES_ENABLED", "1")

        assert data_map_health.resolve_route_probe_target("acme-notes") == "research_host"
        t_name, t_args = data_map_health.build_route_probe_spec("acme-notes", "research")
        assert t_name == "research"
        assert t_args == {"route": "acme-notes", "operation": "list", "limit": 1}
        assert data_map_health.resolve_research_host_probe_call("acme-notes", t_args) == (
            "acme-notes",
            "list",
            {"limit": 1},
        )

        called: list[tuple[str, str, dict[str, Any]]] = []

        async def _fake_rh_caller(
            conn_id: str,
            op_name: str,
            args: dict[str, Any],
            *,
            timeout_s: float = 10.0,
        ) -> dict[str, Any]:
            _ = timeout_s
            called.append((conn_id, op_name, dict(args)))
            if conn_id == "acme-notes":
                return {
                    "ok": True,
                    "results": [{"document_id": "acme:1", "publish_date": "2026-11-30"}],
                }
            return {
                "ok": True,
                "results": [{"document_id": "wiki:1", "date": "2026-11-29"}],
            }

        async def _fake_ok_probe(*, timeout_s: float = 10.0) -> dict[str, Any]:
            _ = timeout_s
            return {"latest_date": "2026-11-30"}

        summary = asyncio.run(
            data_map_health.run_all_health_checks(
                research_host_caller=_fake_rh_caller,
                web_search_prober=_fake_ok_probe,
                x_search_prober=_fake_ok_probe,
                market_quote_prober=_fake_ok_probe,
                sec_filings_prober=_fake_ok_probe,
                persist=False,
            )
        )
        assert ("acme-notes", "list", {"limit": 1}) in called
        by_id = {row["source_id"]: row for row in summary["results"]}
        assert "acme-notes" in by_id
        assert by_id["acme-notes"]["status"] == "available"
        assert by_id["acme-notes"]["latest_date"] == "2026-11-30"


class TestExtraPluginFederatedAndImages:
    def test_federated_connector_supports_capability_none_extension_source(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _reset_env(monkeypatch)
        extra_root = tmp_path / "extra_plugins"
        _write_acme_plugin(extra_root)
        monkeypatch.setenv("APP_ENV", "core")
        monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(extra_root))
        monkeypatch.setenv("DALTON_PLUGIN_ACME_NOTES_ENABLED", "1")

        registry = ConnectorRegistry()
        wiki_store = OpenWikiStore(tmp_path / "data_root")

        async def _acme_search(
            query: str,
            start: str | None,
            end: str | None,
            limit: int,
            params: dict[str, Any],
            caller: str,
        ) -> dict[str, Any]:
            _ = (start, end, limit, params, caller)
            return {
                "ok": True,
                "status": "ok",
                "count": 1,
                "results": [
                    {
                        "document_id": "acme:101",
                        "canonical_id": "acme:101",
                        "source": "acme-notes",
                        "original_source": "Acme Desk",
                        "title": f"Note about {query}",
                        "date": "2026-11-30",
                        "snippet": "Summary snippet",
                    }
                ],
            }

        async def _acme_read(document: str, params: dict[str, Any]) -> dict[str, Any]:
            _ = params
            return {"ok": True, "status": "ok", "document_id": document, "body": "Full note body"}

        registry.register_federated_source(
            "acme-notes",
            None,
            search_fn=_acme_search,
            allowed_params=frozenset({"sender", "search_mode"}),
            prefixes=("acme",),
            fuse_local=True,
            provenance_identity="news",
        )
        registry.register_prefix_reader("acme", None, _acme_read, source_id="acme-notes")

        fed = FederatedResearchConnector(registry, wiki_store)
        # Works even with empty built-in capabilities because extension source is enabled.
        tools = fed.list_tools(active_caps=frozenset())
        search_tool = next(t for t in tools if t["name"] == "search")
        assert "acme-notes" in search_tool["description"]
        read_tool = next(t for t in tools if t["name"] == "read")
        assert "'acme:'" in read_tool["description"]

        search_res = asyncio.run(
            fed.call_tool("search", {"query": "compute"}, active_caps=frozenset())
        )
        assert search_res["ok"] is True
        assert len(search_res["results"]) == 1
        assert search_res["results"][0]["document_id"] == "acme:101"
        assert search_res["_sources"][0]["identity"] == "news"

        explicit_res = asyncio.run(
            fed.call_tool(
                "search",
                {"query": "compute", "params": {"sources": ["acme-notes"]}},
                active_caps=frozenset(),
            )
        )
        assert explicit_res["ok"] is True
        assert explicit_res["result_count"] == 1

        read_res = asyncio.run(
            fed.call_tool("read", {"document": "acme:101"}, active_caps=frozenset())
        )
        assert read_res["ok"] is True
        assert read_res["body"] == "Full note body"

        # Unknown source still returns bad_request.
        unknown_res = asyncio.run(
            fed.call_tool(
                "search",
                {"query": "compute", "params": {"sources": ["nonexistent-source"]}},
                active_caps=frozenset({CapabilityId.COMPANY_WIKI}),
            )
        )
        assert unknown_res["ok"] is False
        assert unknown_res["status"] == "bad_request"

        # Disable the extension plugin -> search & read return capability_disabled.
        monkeypatch.setenv("DALTON_PLUGIN_ACME_NOTES_ENABLED", "0")
        disabled_search = asyncio.run(
            fed.call_tool(
                "search",
                {"query": "compute", "params": {"sources": ["acme-notes"]}},
                active_caps=frozenset({CapabilityId.COMPANY_WIKI}),
            )
        )
        assert disabled_search["ok"] is False
        assert disabled_search["status"] == "capability_disabled"

        disabled_read = asyncio.run(
            fed.call_tool(
                "read",
                {"document": "acme:101"},
                active_caps=frozenset({CapabilityId.COMPANY_WIKI}),
            )
        )
        assert disabled_read["ok"] is False
        assert disabled_read["status"] == "capability_disabled"

    def test_image_source_whitelist_and_wiki_store_read_image_gating(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _reset_env(monkeypatch)
        extra_root = tmp_path / "extra_plugins"
        _write_acme_plugin(extra_root, image_source=True)
        monkeypatch.setenv("APP_ENV", "core")
        monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(extra_root))
        monkeypatch.setenv("DALTON_PLUGIN_ACME_NOTES_ENABLED", "1")

        assert extra_image_source_ids() == frozenset({"acme-notes"})

        img_mod = _load_research_images_module()
        assert "acme-notes" in img_mod.allowed_sources()
        assert "acme-notes" not in img_mod.SOURCES

        # Seed a minimal image row owned by `acme-notes` and verify OpenWikiStore.read_image gating.
        data_root = tmp_path / "data_root"
        wiki_store = OpenWikiStore(data_root)
        img_id = wiki_store.register_image_asset(
            image_bytes=b"\x89PNG\r\n\x1a\nfake-image-payload",
            suffix=".png",
            source="acme-notes",
            doc_key="acme:101",
            title="Chart 1",
            doc_date="2026-11-30",
            metadata={"original_source": "Acme Desk"},
            created_at="2026-11-30T00:00:00Z",
        )

        code_on, res_on = wiki_store.read_image(img_id, active_caps=frozenset())
        assert code_on == 200
        assert res_on["ok"] is True
        assert res_on["document"]["source"] == "acme-notes"

        monkeypatch.setenv("DALTON_PLUGIN_ACME_NOTES_ENABLED", "0")
        code_off, res_off = wiki_store.read_image(img_id, active_caps=frozenset())
        assert code_off == 403
        assert res_off["status"] == "capability_disabled"
