"""Anti-leakage registration gates and unit tests for Standalone Core capabilities (Batch 2a, §3.1–§3.4)."""

from __future__ import annotations

import ast
import asyncio
from contextlib import asynccontextmanager
import gc
import importlib
import inspect
import json
import logging
import re
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import httpx
import psycopg
from psycopg_pool import AsyncConnectionPool
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from langchain_core.tools import BaseTool

from ptc_agent import config as ptc_config_mod
from ptc_agent.config.core import CoreConfig, MCPConfig, MCPServerConfig
from ptc_agent.core import mcp_registry as mcp_registry_mod
from ptc_agent.core.mcp_registry import MCPRegistry
from src.config import env as app_env_mod
from src.config.core import clear_config_cache
from src.dalton import access_tiers as access_tiers_mod
from src.dalton import sharing as sharing_mod
from src.dalton.app import channels_router as channels_router_mod
from src.dalton.app import dalton_router
from src.dalton.autonomy import system_jobs as system_jobs_mod
from src.dalton.autonomy.probes import cnhk as cnhk_mod
from src.dalton.capabilities import (
    BACKGROUND_LOOP_REGISTRY,
    BUNDLED_PLUGIN_CAPABILITY_MAP,
    CAPABILITY_SPECS,
    CORE_CAPABILITY,
    DALTON_ROUTE_CAPABILITY_REGISTRY,
    MCP_SERVER_CAPABILITY_MAP,
    CapabilityId,
    capabilities_fingerprint,
    disabled_channel_names,
    effective_capabilities,
    filter_reconnect_targets,
    filter_reconnectable_builtin_mcp,
    has_capability,
    start_mcp_builtin_reconnect_task,
)
from src.dalton.data_jobs import scheduler as data_jobs_scheduler_mod
from src.dalton.data_jobs.scheduler import is_data_jobs_scheduler_enabled
from src.dalton.data_map import health as health_mod
from src.dalton.database import search as search_db_mod
from src.dalton.notify import channel_transport as transport_mod
from src.dalton.notify import dispatch as dispatch_mod
from src.dalton.profile import DeploymentProfile
from src.dalton.services import transcriptions as svc_transcriptions
from src.dalton.settings import (
    get_dalton_bridge_base_url,
    get_dalton_channel_gateway_url,
    get_dalton_config,
    get_dalton_researchdata_url,
    notify_via_gateway_enabled,
)
from src.dalton.tools import DALTON_TOOL_REGISTRY, build_dalton_tools
from src.dalton.tools import conversation_tools as conversation_tools_mod
from src.dalton.tools import ingest_tools as ingest_tools_mod
from src.dalton.tools import wiki_tools as wiki_tools_mod
from src.dalton import transcription_storage as transcription_storage_mod
from src.server.app import setup as server_setup_mod
from src.server.auth import jwt_bearer as jwt_bearer_mod
from src.server.auth import oauth_resource as oauth_resource_mod
from src.server.database import pool as db_pool_mod
from src.server.database import user as user_db_mod
from src.server.services import brand_icons as brand_icons_mod
from src.server.services import heap_settle as heap_settle_mod
from src.server.services.report_back.handoff import retired_names as retired_names_mod
from src.server.services.runs import restart_drain as restart_drain_mod
from src.server.utils.api import get_current_user_id
from src.tools.messaging import tools as messaging_tools_mod
from src.utils.cache import redis_cache as redis_cache_mod

REPO_ROOT = Path(__file__).resolve().parents[3]
DALTON_TOOLS_DIR = REPO_ROOT / "src" / "dalton" / "tools"
DALTON_APP_DIR = REPO_ROOT / "src" / "dalton" / "app"
RESEARCH_HOST_APP_PATH = REPO_ROOT / "src" / "dalton" / "research_host" / "app.py"
DEPLOYMENT_CREDENTIALS_ROUTER_PATH = (
    REPO_ROOT / "src" / "dalton" / "deployment_credentials" / "router.py"
)
SETUP_PY_PATH = REPO_ROOT / "src" / "server" / "app" / "setup.py"
EVERFLOW_MANIFEST_PATH = (
    REPO_ROOT / "tests" / "unit" / "dalton" / "snapshots" / "everflow" / "app_env_dalton" / "manifest.json"
)

# Explicit independent proprietary lists (NOT derived from DALTON_TOOL_REGISTRY /
# DALTON_ROUTE_CAPABILITY_REGISTRY, preventing circular validation).
# Note: Batch 3 promotes open-source `company_wiki` (`ingest_company_wiki`, and
# `ingest_research` scoped to wiki) to a default Core capability; commercial
# `ingest_sales_note` remains Everflow-proprietary.
EXPLICIT_PROPRIETARY_TOOLS: frozenset[str] = frozenset(
    {
        "feishu_read",
        "feishu_list_wiki",
        "feishu_create_doc",
        "feishu_append",
        "feishu_grant_access",
        "ingest_sales_note",
        "prepare_transcription",
        "conversation_search",
        "dalton_notify_settings",
        "dalton_report_delivery",
        "automation_report",
        "market_digest_inputs",
        "market_digest_output",
        "ai_finance_prepare",
        "ai_finance_read",
        "ai_finance_signals",
        "ai_finance_report",
        "podcast_weekly_read",
        "podcast_weekly_write",
        "report_issue",
        "send_message",
        "list_message_targets",
    }
)

EXPLICIT_PROPRIETARY_ROUTE_PREFIXES: tuple[str, ...] = (
    "/api/v1/dalton/channels/",
    "/api/v1/dalton/transcriptions",
    "/api/v1/oauth/",
    "/api/v1/dalton/native-models/",
    "/api/v1/dalton/feishu/",
    "/api/v1/dalton/notify/",
    "/api/v1/dalton/internal/llm/",
    "/api/v1/dalton/internal/model-availability/",
)

_CLEAR_CAP_ENV_VARS: tuple[str, ...] = (
    "APP_ENV",
    "DALTON_PROFILE",
    "DALTON_HOST_PLATFORM",
    "DALTON_ENABLED",
    "DALTON_OPS_JOBS_VIA_BRIDGE",
    "DALTON_OPS_STATUS_FILE",
    "DALTON_RESEARCHDATA_URL",
    "DALTON_BRIDGE_URL",
    "DALTON_BRIDGE_TOKEN",
    "DALTON_BRIDGE_ADMIN_TOKEN",
    "DALTON_BRIDGE_MCP_URL",
    "DALTON_BRIDGE_PORT",
    "CHANNEL_GATEWAY_URL",
    "GATEWAY_PORT",
    "INTERNAL_SERVICE_TOKEN",
    "DALTON_NOTIFY_VIA_GATEWAY",
    "DALTON_TRANSCRIPTION_ENABLED",
    "DALTON_TRANSCRIPTION_RECONCILE_ENABLED",
    "DALTON_ASR_STORAGE_ENDPOINT_URL",
    "DALTON_ASR_STORAGE_BUCKET_NAME",
    "DALTON_ASR_STORAGE_ACCESS_KEY_ID",
    "DALTON_ASR_STORAGE_SECRET_ACCESS_KEY",
    "DALTON_DATA_JOBS_ENABLED",
    "DALTON_ARTIFACT_PUBLISHING_ENABLED",
    "DALTON_COVERAGE_UNITS_ENABLED",
    "DALTON_PROBLEM_REPORTS_ENABLED",
    "BRAND_NAME",
    "TAVILY_API_KEY",
    "SERPER_API_KEY",
    "BOCHA_API_KEY",
    "GEMINI_API_KEY",
    *(spec.env_var for spec in CAPABILITY_SPECS.values()),
)


def _clean_cap_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    app_env: str | None = None,
    dalton_profile: str | None = None,
) -> None:
    for var in _CLEAR_CAP_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    if app_env is not None:
        monkeypatch.setenv("APP_ENV", app_env)
    if dalton_profile is not None:
        monkeypatch.setenv("DALTON_PROFILE", dalton_profile)
    clear_config_cache()
    get_dalton_config.cache_clear()


def _install_no_outbound_http_guard(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Fail immediately if any code tries to open an outbound httpx.AsyncClient."""

    def _forbidden_client(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(
            f"Unexpected outbound httpx.AsyncClient creation when capabilities are disabled: "
            f"args={args!r}, kwargs={kwargs!r}"
        )

    guard = create_autospec(httpx.AsyncClient, side_effect=_forbidden_client)
    monkeypatch.setattr(httpx, "AsyncClient", guard)
    return guard


def _make_dalton_test_app(user_id: str = "test-user-1") -> FastAPI:
    app = FastAPI()
    app.include_router(dalton_router)
    auth_override = create_autospec(get_current_user_id, return_value=user_id)
    app.dependency_overrides[get_current_user_id] = auth_override
    return app


def _enable_all_capabilities(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable every capability (including transcription + storage) for per-cap disable tests."""
    _clean_cap_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_CAP_TRANSCRIPTION", "true")
    monkeypatch.setattr(
        svc_transcriptions,
        "is_transcription_storage_configured",
        create_autospec(
            transcription_storage_mod.is_transcription_storage_configured,
            return_value=True,
        ),
    )


def _fill_path_params(path: str) -> str:
    """Replace FastAPI ``{param}`` placeholders with safe dummy values."""
    replacements = {
        "job_id": "00000000-0000-0000-0000-000000000001",
        "run_id": "00000000-0000-0000-0000-000000000002",
        "artifact_id": "00000000-0000-0000-0000-000000000003",
        "platform": "feishu",
    }
    return re.sub(
        r"\{([^}:]+)(?::[^}]+)?\}",
        lambda m: replacements.get(m.group(1), "test-id"),
        path,
    )


# ---------------------------------------------------------------------------
# 1. Capability Registry semantics: defaults, precedence, dependencies, hash
# ---------------------------------------------------------------------------


class TestCapabilityRegistry:
    def test_every_capability_has_spec_and_chinese_description(self) -> None:
        assert set(CAPABILITY_SPECS.keys()) == set(CapabilityId)
        for cap, spec in CAPABILITY_SPECS.items():
            assert spec.id is cap
            assert spec.description.strip()
            assert spec.env_var == f"DALTON_CAP_{cap.value.upper()}"

    @pytest.mark.parametrize(
        ("app_env", "dalton_profile"),
        [("core", None), ("", "core"), ("core", "core")],
    )
    def test_core_profile_defaults_all_capabilities_off(
        self,
        monkeypatch: pytest.MonkeyPatch,
        app_env: str,
        dalton_profile: str | None,
    ) -> None:
        # Standalone Core enables `company_wiki` and `upstream_research_skills` by default;
        # every other optional/proprietary capability defaults off.
        _clean_cap_env(monkeypatch, app_env=app_env, dalton_profile=dalton_profile)
        caps = effective_capabilities()
        expected_core = frozenset({CapabilityId.COMPANY_WIKI, CapabilityId.UPSTREAM_RESEARCH_SKILLS})
        assert caps == expected_core
        for cap in CapabilityId:
            expected = cap in expected_core
            assert has_capability(cap) is expected

    @pytest.mark.parametrize("app_env", ["dalton", ""])
    def test_everflow_profile_defaults_all_on_except_transcription(
        self,
        monkeypatch: pytest.MonkeyPatch,
        app_env: str,
    ) -> None:
        _clean_cap_env(monkeypatch, app_env=app_env)
        caps = effective_capabilities()
        expected = frozenset(CapabilityId) - {
            CapabilityId.TRANSCRIPTION,
            CapabilityId.UPSTREAM_RESEARCH_SKILLS,
        }
        assert caps == expected
        assert has_capability(CapabilityId.TRANSCRIPTION) is False
        assert has_capability(CapabilityId.UPSTREAM_RESEARCH_SKILLS) is False
        assert has_capability(CapabilityId.PROBLEM_REPORTS) is True
        assert has_capability(CapabilityId.RESEARCHDATA_BRIDGE) is True
        assert has_capability(CapabilityId.CHANNEL_GATEWAY) is True

    def test_precedence_explicit_env_over_legacy_over_yaml_over_profile(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _clean_cap_env(monkeypatch, app_env="core")

        # Pure YAML override turns on data_jobs in Core
        caps_yaml = effective_capabilities(
            profile=DeploymentProfile.CORE,
            environ={},
            yaml_capabilities={"data_jobs": True},
            conversations_enabled=False,
            data_jobs_enabled=False,
            dalton_enabled=True,
            transcription_storage_configured=False,
        )
        assert CapabilityId.DATA_JOBS in caps_yaml

        # Explicit DALTON_CAP_DATA_JOBS=false overrides YAML True
        caps_explicit_off = effective_capabilities(
            profile=DeploymentProfile.CORE,
            environ={"DALTON_CAP_DATA_JOBS": "false"},
            yaml_capabilities={"data_jobs": True},
            conversations_enabled=False,
            data_jobs_enabled=True,
            dalton_enabled=True,
            transcription_storage_configured=False,
        )
        assert CapabilityId.DATA_JOBS not in caps_explicit_off

        # Explicit DALTON_CAP_DATA_JOBS=true overrides YAML False
        caps_explicit_on = effective_capabilities(
            profile=DeploymentProfile.CORE,
            environ={"DALTON_CAP_DATA_JOBS": "true"},
            yaml_capabilities={"data_jobs": False},
            conversations_enabled=False,
            data_jobs_enabled=False,
            dalton_enabled=True,
            transcription_storage_configured=False,
        )
        assert CapabilityId.DATA_JOBS in caps_explicit_on

        # Unexpanded ${DALTON_RESEARCHDATA_URL} literal must NOT turn bridge on in Core
        monkeypatch.setenv("DALTON_RESEARCHDATA_URL", "${DALTON_RESEARCHDATA_URL}")
        assert has_capability(CapabilityId.RESEARCHDATA_BRIDGE) is False

        # Concrete URL turns bridge on in Core unless DALTON_CAP_RESEARCHDATA_BRIDGE=false
        monkeypatch.setenv("DALTON_RESEARCHDATA_URL", "http://bridge.internal:8960/mcp")
        assert has_capability(CapabilityId.RESEARCHDATA_BRIDGE) is True
        monkeypatch.setenv("DALTON_CAP_RESEARCHDATA_BRIDGE", "false")
        assert has_capability(CapabilityId.RESEARCHDATA_BRIDGE) is False

    def test_explicit_profile_does_not_leak_process_yaml(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 10 (codex low 1): effective_capabilities(profile=...) reads that profile's own YAML."""
        # Reference fingerprints from true process profiles
        _clean_cap_env(monkeypatch, app_env="core")
        true_core_caps = effective_capabilities()
        true_core_fp = capabilities_fingerprint(true_core_caps)

        _clean_cap_env(monkeypatch, app_env="dalton")
        true_ef_caps = effective_capabilities()
        true_ef_fp = capabilities_fingerprint(true_ef_caps)

        # In Everflow process, asking for explicit CORE must NOT inherit Everflow's conversations/data_jobs
        explicit_core = effective_capabilities(profile=DeploymentProfile.CORE)
        assert explicit_core == true_core_caps == frozenset({CapabilityId.COMPANY_WIKI, CapabilityId.UPSTREAM_RESEARCH_SKILLS})
        assert capabilities_fingerprint(explicit_core) == true_core_fp

        # In Core process, asking for explicit EVERFLOW must read Everflow's conversations/data_jobs
        _clean_cap_env(monkeypatch, app_env="core")
        explicit_ef = effective_capabilities(profile=DeploymentProfile.EVERFLOW)
        assert explicit_ef == true_ef_caps
        assert CapabilityId.CONVERSATION_ARCHIVE in explicit_ef
        assert CapabilityId.DATA_JOBS in explicit_ef
        assert capabilities_fingerprint(explicit_ef) == true_ef_fp

    def test_dependency_rules_force_children_off(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _clean_cap_env(monkeypatch, app_env="core")
        monkeypatch.setenv("DALTON_HOST_PLATFORM", "macos")

        bridge_children = (
            CapabilityId.FEISHU_DOCS,
        )
        decoupled_research_caps = (
            CapabilityId.GUIDEPOINT,
            CapabilityId.COMPANY_WIKI,
            CapabilityId.SALES_NOTES,
            CapabilityId.TMTB,
            CapabilityId.FUNDA_AI,
            CapabilityId.ALPHAENGINE,
            CapabilityId.ESTIMATES,
            CapabilityId.CN_HK,
            CapabilityId.COMMUNITY_SOURCES,
        )
        for child in bridge_children:
            monkeypatch.setenv(CAPABILITY_SPECS[child].env_var, "true")
        monkeypatch.setattr(
            svc_transcriptions,
            "is_transcription_storage_configured",
            create_autospec(
                transcription_storage_mod.is_transcription_storage_configured,
                return_value=True,
            ),
        )
        assert effective_capabilities() == frozenset({CapabilityId.COMPANY_WIKI, CapabilityId.UPSTREAM_RESEARCH_SKILLS})

        # Batch 3 + Batch 4: decoupled research connector capabilities run without RESEARCHDATA_BRIDGE
        for cap in decoupled_research_caps:
            monkeypatch.setenv(CAPABILITY_SPECS[cap].env_var, "true")
        caps_research_only = effective_capabilities()
        assert CapabilityId.RESEARCHDATA_BRIDGE not in caps_research_only
        assert set(decoupled_research_caps).issubset(caps_research_only)
        assert CapabilityId.FEISHU_DOCS not in caps_research_only
        for cap in decoupled_research_caps:
            monkeypatch.delenv(CAPABILITY_SPECS[cap].env_var, raising=False)

        # Batch 2: TRANSCRIPTION is decoupled from RESEARCHDATA_BRIDGE, requiring only
        # its own switch + dedicated ASR storage.
        monkeypatch.setenv("DALTON_CAP_TRANSCRIPTION", "true")
        caps_transcription_only = effective_capabilities()
        assert caps_transcription_only == frozenset(
            {CapabilityId.TRANSCRIPTION, CapabilityId.COMPANY_WIKI, CapabilityId.UPSTREAM_RESEARCH_SKILLS}
        )

        monkeypatch.setenv("DALTON_CAP_RESEARCHDATA_BRIDGE", "true")
        caps = effective_capabilities()
        assert CapabilityId.RESEARCHDATA_BRIDGE in caps
        assert CapabilityId.TRANSCRIPTION in caps
        for child in bridge_children:
            assert child in caps

        monkeypatch.setattr(
            svc_transcriptions,
            "is_transcription_storage_configured",
            create_autospec(
                transcription_storage_mod.is_transcription_storage_configured,
                return_value=False,
            ),
        )
        caps_no_storage = effective_capabilities()
        assert CapabilityId.TRANSCRIPTION not in caps_no_storage
        assert CapabilityId.FEISHU_DOCS in caps_no_storage

        for ch in (
            CapabilityId.CHANNEL_FEISHU,
            CapabilityId.CHANNEL_DISCORD,
            CapabilityId.CHANNEL_WEIXIN,
        ):
            monkeypatch.setenv(CAPABILITY_SPECS[ch].env_var, "true")
        assert has_capability(CapabilityId.CHANNEL_FEISHU) is False
        assert has_capability(CapabilityId.CHANNEL_DISCORD) is False
        assert has_capability(CapabilityId.CHANNEL_WEIXIN) is False

        monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "true")
        assert has_capability(CapabilityId.CHANNEL_FEISHU) is True
        assert has_capability(CapabilityId.CHANNEL_DISCORD) is True
        assert has_capability(CapabilityId.CHANNEL_WEIXIN) is True

    def test_fingerprint_is_stable_and_sensitive_without_mutable_cache(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _clean_cap_env(monkeypatch, app_env="core")
        fp_core_1 = capabilities_fingerprint()
        fp_core_2 = capabilities_fingerprint()
        assert len(fp_core_1) == 16
        assert fp_core_1 == fp_core_2

        monkeypatch.setenv("DALTON_CAP_DATA_JOBS", "true")
        fp_with_jobs = capabilities_fingerprint()
        assert fp_with_jobs != fp_core_1

        monkeypatch.delenv("DALTON_CAP_DATA_JOBS", raising=False)
        assert capabilities_fingerprint() == fp_core_1

        _clean_cap_env(monkeypatch, app_env="dalton")
        fp_everflow = capabilities_fingerprint()
        assert fp_everflow != fp_core_1

    def test_host_platform_exclusively_gates_alphaengine_independent_of_sys_platform(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Batch 1 (§7.1 #1): DALTON_HOST_PLATFORM=macos|linux alone gates alphaengine; sys.platform has zero effect."""
        import sys
        from src.dalton.capabilities import resolve_host_platform

        _clean_cap_env(monkeypatch, app_env="dalton")
        monkeypatch.setenv("DALTON_HOST_PLATFORM", "macos")
        monkeypatch.setattr(sys, "platform", "linux")
        assert resolve_host_platform() == "macos"
        assert has_capability(CapabilityId.ALPHAENGINE) is True

        monkeypatch.setenv("DALTON_HOST_PLATFORM", "linux")
        monkeypatch.setattr(sys, "platform", "darwin")
        assert resolve_host_platform() == "linux"
        assert has_capability(CapabilityId.ALPHAENGINE) is False

        # Core profile with bridge + alphaengine explicitly on still requires DALTON_HOST_PLATFORM=macos
        _clean_cap_env(monkeypatch, app_env="core")
        monkeypatch.setenv("DALTON_CAP_RESEARCHDATA_BRIDGE", "true")
        monkeypatch.setenv("DALTON_CAP_ALPHAENGINE", "true")
        monkeypatch.setattr(sys, "platform", "darwin")
        assert resolve_host_platform() == "linux"
        assert has_capability(CapabilityId.ALPHAENGINE) is False

        monkeypatch.setenv("DALTON_HOST_PLATFORM", "macos")
        monkeypatch.setattr(sys, "platform", "linux")
        assert resolve_host_platform() == "macos"
        assert has_capability(CapabilityId.ALPHAENGINE) is True


# ---------------------------------------------------------------------------
# 2. Anti-leakage gate #1: src/dalton/tools/ (constructed tools + AST + per-cap)
# ---------------------------------------------------------------------------


def _construct_all_exported_dalton_tools() -> dict[str, set[str]]:
    """Import every ``src/dalton/tools/*.py``, construct actual ``BaseTool`` objects, and collect their real ``.name``."""
    discovered: dict[str, set[str]] = {}
    for py_file in sorted(DALTON_TOOLS_DIR.glob("*.py")):
        if py_file.name == "__init__.py":
            continue
        mod = importlib.import_module(f"src.dalton.tools.{py_file.stem}")
        found_names: set[str] = set()

        # 1) Module-level BaseTool instances
        for obj in vars(mod).values():
            if isinstance(obj, BaseTool):
                found_names.add(obj.name)

        # 2) Exported factory functions (create_* / build_*) returning BaseTool or list[BaseTool]
        for attr_name, obj in vars(mod).items():
            if not callable(obj) or getattr(obj, "__module__", None) != mod.__name__:
                continue
            if not (attr_name.startswith("create_") or attr_name.startswith("build_")):
                continue
            if inspect.iscoroutinefunction(obj):
                continue
            sig = inspect.signature(obj)
            # Invoke across both roles when factory accepts `role`
            param_names = set(sig.parameters.keys())
            call_variants: list[dict[str, Any]] = []
            if "role" in param_names:
                for role in ("analyst", "chief_of_staff"):
                    kw: dict[str, Any] = {"role": role}
                    if "filesystem_backend" in param_names:
                        kw["filesystem_backend"] = None
                    call_variants.append(kw)
            else:
                kw = {}
                if "filesystem_backend" in param_names:
                    kw["filesystem_backend"] = None
                if "allow_home_workspace" in param_names:
                    kw["allow_home_workspace"] = False
                # Skip helpers with required positional arguments without defaults
                required_missing = [
                    p.name
                    for p in sig.parameters.values()
                    if p.default is inspect.Parameter.empty
                    and p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
                    and p.name not in kw
                ]
                if not required_missing:
                    call_variants.append(kw)

            for kw in call_variants:
                result = obj(**kw)
                if isinstance(result, BaseTool):
                    found_names.add(result.name)
                elif isinstance(result, (list, tuple)):
                    for item in result:
                        if isinstance(item, BaseTool):
                            found_names.add(item.name)

        if found_names:
            discovered[py_file.name] = found_names
    return discovered


def _scan_tool_decorators_ast() -> list[str]:
    """Ensure every ``@tool(...)`` / ``StructuredTool`` definition in ``src/dalton/tools/`` is accounted for."""
    missing_factories: list[str] = []
    for py_file in sorted(DALTON_TOOLS_DIR.glob("*.py")):
        if py_file.name == "__init__.py":
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        has_tool_def = False
        has_factory = False
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith(("create_", "build_")):
                    has_factory = True
                for dec in node.decorator_list:
                    if isinstance(dec, ast.Name) and dec.id == "tool":
                        has_tool_def = True
                    elif isinstance(dec, ast.Call) and isinstance(dec.func, ast.Name) and dec.func.id == "tool":
                        has_tool_def = True
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Attribute) and node.func.attr == "from_function":
                    has_tool_def = True
                elif isinstance(node.func, ast.Name) and node.func.id == "StructuredTool":
                    has_tool_def = True
        if has_tool_def and not has_factory:
            missing_factories.append(py_file.name)
    return missing_factories


class TestDaltonToolsRegistrationGate:
    def test_every_constructed_tool_in_src_dalton_tools_is_explicitly_registered(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _enable_all_capabilities(monkeypatch)
        assert _scan_tool_decorators_ast() == [], (
            "Found tool module(s) with @tool/StructuredTool but no create_*/build_* factory"
        )
        discovered = _construct_all_exported_dalton_tools()
        assert discovered, "Expected to construct BaseTool instances from src/dalton/tools/"

        registered_by_module: dict[str, set[str]] = {}
        for entry in DALTON_TOOL_REGISTRY:
            valid_cap = (
                entry.capability is CORE_CAPABILITY
                or isinstance(entry.capability, CapabilityId)
                or (
                    isinstance(entry.capability, tuple)
                    and len(entry.capability) > 0
                    and all(isinstance(c, CapabilityId) for c in entry.capability)
                )
            )
            assert valid_cap, (
                f"Tool registration {entry.id!r} has invalid capability={entry.capability!r}"
            )
            mod_file = entry.module.rsplit(".", 1)[-1] + ".py"
            registered_by_module.setdefault(mod_file, set()).update(entry.tool_names)

        unregistered: list[str] = []
        for fname, names in sorted(discovered.items()):
            reg_names = registered_by_module.get(fname, set())
            for tname in sorted(names - reg_names):
                unregistered.append(f"{fname}:{tname}")

        assert not unregistered, (
            "Unregistered Dalton tool(s) constructed from src/dalton/tools/ — register each in "
            "src/dalton/tools/__init__.py::DALTON_TOOL_REGISTRY: " + ", ".join(unregistered)
        )

        stale: list[str] = []
        for fname, reg_names in sorted(registered_by_module.items()):
            actual_names = discovered.get(fname, set())
            for tname in sorted(reg_names - actual_names):
                stale.append(f"{fname}:{tname}")
        assert not stale, f"Stale tool name(s) in DALTON_TOOL_REGISTRY: {', '.join(stale)}"

    def test_no_explicit_proprietary_tool_is_marked_core(self) -> None:
        """Item 11 (grok 2): independent check that proprietary tools are never tagged CORE_CAPABILITY."""
        wrongly_core: list[str] = []
        for entry in DALTON_TOOL_REGISTRY:
            if entry.capability is CORE_CAPABILITY:
                for tname in entry.tool_names:
                    if tname in EXPLICIT_PROPRIETARY_TOOLS:
                        wrongly_core.append(f"{entry.id}:{tname}")
        assert not wrongly_core, f"Proprietary tool(s) wrongly marked CORE_CAPABILITY: {wrongly_core}"

    def test_each_capability_gated_tool_unmounts_when_its_capability_is_disabled(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 11: individually disable each registered capability and verify its tools actually vanish."""
        for entry in DALTON_TOOL_REGISTRY:
            if entry.capability is CORE_CAPABILITY and not entry.any_capabilities:
                continue
            _enable_all_capabilities(monkeypatch)
            if entry.any_capabilities:
                required_caps = entry.any_capabilities
            else:
                cap = entry.capability
                required_caps = cap if isinstance(cap, tuple) else (cap,)
            cap_label = "|".join(c.value for c in required_caps)
            for role in sorted(entry.roles):
                mounted_on = {t.name for t in build_dalton_tools(role, None, user_tier="internal")}
                for tname in entry.tool_names:
                    assert tname in mounted_on, (
                        f"Expected {tname!r} to be mounted when {cap_label} is enabled ({role})"
                    )

            for c in required_caps:
                monkeypatch.setenv(CAPABILITY_SPECS[c].env_var, "false")
            for role in sorted(entry.roles):
                mounted_off = {t.name for t in build_dalton_tools(role, None, user_tier="internal")}
                for tname in entry.tool_names:
                    assert tname not in mounted_off, (
                        f"Tool {tname!r} stayed mounted when {cap_label} was disabled ({role})"
                    )

    @pytest.mark.parametrize(
        ("app_env", "dalton_profile"),
        [("core", None), ("", "core")],
    )
    @pytest.mark.parametrize("role", ["analyst", "chief_of_staff"])
    @pytest.mark.parametrize("tier", ["admin", "internal", "external", None])
    def test_core_profile_mounts_zero_explicit_proprietary_tools(
        self,
        monkeypatch: pytest.MonkeyPatch,
        app_env: str,
        dalton_profile: str | None,
        role: str,
        tier: str | None,
    ) -> None:
        _clean_cap_env(monkeypatch, app_env=app_env, dalton_profile=dalton_profile)
        monkeypatch.setattr(app_env_mod, "CHANNEL_GATEWAY_URL", "http://127.0.0.1:8962")
        monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "tok-test")

        mounted = {t.name for t in build_dalton_tools(role, None, user_tier=tier)}
        mounted |= {t.name for t in messaging_tools_mod.build_messaging_tools(role)}  # type: ignore[arg-type]

        leaked = sorted(mounted & EXPLICIT_PROPRIETARY_TOOLS)
        assert not leaked, (
            f"Proprietary tool(s) leaked in core profile ({role}, tier={tier}): {leaked}"
        )

        # Verify core skeleton tools remain mounted
        assert "knowledge_update" in mounted
        assert "knowledge_read" in mounted
        assert "check_language" in mounted
        assert "dalton_check_done" in mounted
        assert "dalton_system_jobs" in mounted
        assert "switch_thread_model" in mounted
        assert "dalton_monitor" in mounted
        if role == "analyst":
            assert "check_draft" in mounted
            assert "publish_report" in mounted
        else:
            assert "dalton_coverage" in mounted
            assert "dalton_coverage_board" in mounted

    @pytest.mark.parametrize("app_env", ["dalton", ""])
    def test_everflow_profile_tool_list_matches_snapshot_exactly(
        self,
        monkeypatch: pytest.MonkeyPatch,
        app_env: str,
    ) -> None:
        _clean_cap_env(monkeypatch, app_env=app_env)
        manifest = json.loads(EVERFLOW_MANIFEST_PATH.read_text(encoding="utf-8"))
        all_known_dalton_tools = {
            tname for entry in DALTON_TOOL_REGISTRY for tname in entry.tool_names
        }

        for role, key in (
            ("analyst", "main_tools_analyst"),
            ("chief_of_staff", "main_tools_chief_of_staff"),
        ):
            expected_dalton = sorted(set(manifest[key]) & all_known_dalton_tools)
            actual_dalton = sorted(
                t.name for t in build_dalton_tools(role, None, user_tier="internal")
            )
            assert actual_dalton == expected_dalton

    def test_explicit_conversation_archive_cap_mounts_tool_and_keeps_tier_gate(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 9 (codex medium 6): DALTON_CAP_CONVERSATION_ARCHIVE=true mounts conversation_search in Core."""
        _clean_cap_env(monkeypatch, app_env="core")
        assert "conversation_search" not in {
            t.name for t in build_dalton_tools("analyst", None, user_tier="internal")
        }

        monkeypatch.setenv("DALTON_CAP_CONVERSATION_ARCHIVE", "true")
        assert has_capability(CapabilityId.CONVERSATION_ARCHIVE) is True
        for role in ("analyst", "chief_of_staff"):
            assert "conversation_search" in {
                t.name for t in build_dalton_tools(role, None, user_tier="internal")
            }
            assert "conversation_search" in {
                t.name for t in build_dalton_tools(role, None, user_tier="admin")
            }
            # External tier check must remain enforced
            assert "conversation_search" not in {
                t.name for t in build_dalton_tools(role, None, user_tier="external")
            }


# ---------------------------------------------------------------------------
# 3. Anti-leakage gate #2: src/dalton/app/ routes + per-route runtime 404
# ---------------------------------------------------------------------------


def _scan_dalton_app_routes_ast() -> set[tuple[str, str]]:
    """AST-scan every ``src/dalton/app/*.py`` and ``src/dalton/research_host/app.py`` for route handlers."""
    route_methods = {"get", "post", "put", "patch", "delete", "api_route"}
    discovered: set[tuple[str, str]] = set()
    scan_targets: list[tuple[str, Path]] = [
        (py_file.name, py_file)
        for py_file in sorted(DALTON_APP_DIR.glob("*.py"))
        if py_file.name != "__init__.py"
    ]
    if RESEARCH_HOST_APP_PATH.is_file():
        scan_targets.append(("research_host/app.py", RESEARCH_HOST_APP_PATH))
    if DEPLOYMENT_CREDENTIALS_ROUTER_PATH.is_file():
        scan_targets.append(
            ("deployment_credentials/router.py", DEPLOYMENT_CREDENTIALS_ROUTER_PATH)
        )

    for file_key, py_file in scan_targets:
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    if (
                        isinstance(dec, ast.Call)
                        and isinstance(dec.func, ast.Attribute)
                        and dec.func.attr in route_methods
                    ):
                        discovered.add((file_key, node.name))
                        break
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_api_route"
            ):
                endpoint_arg = node.args[1] if len(node.args) >= 2 else next(
                    (kw.value for kw in node.keywords if kw.arg == "endpoint"),
                    None,
                )
                if isinstance(endpoint_arg, ast.Name):
                    discovered.add((file_key, endpoint_arg.id))
                else:
                    discovered.add((file_key, f"<add_api_route@L{node.lineno}>"))
    return discovered


def _mounted_dalton_app_routes() -> list[tuple[str, str, str, str]]:
    """Inspect real mounted ``APIRoute`` objects under ``src/dalton/app/``: ``(method, path, file, handler)``."""
    out: list[tuple[str, str, str, str]] = []
    for route in dalton_router.routes:
        if not isinstance(route, APIRoute):
            continue
        mod_name = getattr(route.endpoint, "__module__", "")
        if not mod_name.startswith("src.dalton.app."):
            continue
        fname = mod_name.rsplit(".", 1)[-1] + ".py"
        handler = route.endpoint.__name__
        for method in sorted(route.methods or ()):
            if method == "HEAD":
                continue
            out.append((method, route.path, fname, handler))
    return out


class TestDaltonRoutesRegistrationGate:
    def test_every_mounted_and_ast_route_in_src_dalton_app_is_registered(self) -> None:
        ast_discovered = _scan_dalton_app_routes_ast()
        mounted = _mounted_dalton_app_routes()
        mounted_keys = {(fname, handler) for _, _, fname, handler in mounted}
        assert ast_discovered and mounted_keys

        all_discovered = ast_discovered | mounted_keys
        registered = set(DALTON_ROUTE_CAPABILITY_REGISTRY.keys())
        unregistered = sorted(all_discovered - registered)
        assert not unregistered, (
            "Unregistered Dalton API route(s) found in src/dalton/app/ — register each in "
            "src/dalton/capabilities.py::DALTON_ROUTE_CAPABILITY_REGISTRY: "
            + ", ".join(f"{f}:{fn}" for f, fn in unregistered)
        )

        stale = sorted(registered - all_discovered)
        assert not stale, (
            "Stale entry(ies) in DALTON_ROUTE_CAPABILITY_REGISTRY: "
            + ", ".join(f"{f}:{fn}" for f, fn in stale)
        )

        # Independent prefix check: no route under a proprietary prefix may be marked CORE_CAPABILITY
        wrongly_core: list[str] = []
        for method, path, fname, handler in mounted:
            if any(path.startswith(prefix) for prefix in EXPLICIT_PROPRIETARY_ROUTE_PREFIXES):
                if DALTON_ROUTE_CAPABILITY_REGISTRY[(fname, handler)] is CORE_CAPABILITY:
                    wrongly_core.append(f"{method} {path} ({fname}:{handler})")
        assert not wrongly_core, f"Proprietary route(s) wrongly marked CORE_CAPABILITY: {wrongly_core}"

    def test_every_capability_gated_route_returns_404_when_each_required_capability_is_disabled(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 6 & Item 11: test EVERY registered non-CORE route individually (no hand-written subset)."""
        _install_no_outbound_http_guard(monkeypatch)
        client = TestClient(_make_dalton_test_app())
        tested_count = 0

        for method, path, fname, handler in _mounted_dalton_app_routes():
            reg = DALTON_ROUTE_CAPABILITY_REGISTRY[(fname, handler)]
            if reg is CORE_CAPABILITY:
                continue
            required_caps = reg if isinstance(reg, tuple) else (reg,)
            concrete_path = _fill_path_params(path)

            for cap in required_caps:
                _enable_all_capabilities(monkeypatch)
                monkeypatch.setenv(CAPABILITY_SPECS[cap].env_var, "false")
                resp = client.request(method, concrete_path)
                assert resp.status_code == 404, (
                    f"{method} {concrete_path} ({fname}:{handler}) returned {resp.status_code} "
                    f"instead of 404 when {cap.value}=false: {resp.text}"
                )
                tested_count += 1

        assert tested_count >= 50, f"Expected to test all gated routes, only tested {tested_count}"

    def test_explicit_proprietary_prefixes_all_404_in_core(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _clean_cap_env(monkeypatch, app_env="core")
        _install_no_outbound_http_guard(monkeypatch)
        client = TestClient(_make_dalton_test_app())

        matched = [
            (method, path)
            for method, path, _, _ in _mounted_dalton_app_routes()
            if any(path.startswith(prefix) for prefix in EXPLICIT_PROPRIETARY_ROUTE_PREFIXES)
        ]
        assert matched, "Expected proprietary routes mounted on dalton_router"
        for method, path in matched:
            resp = client.request(method, _fill_path_params(path))
            assert resp.status_code == 404, f"Core {method} {path} returned {resp.status_code}: {resp.text}"

        # Also verify ops-* and data:* system-job mutations return 404 in Core
        for path in (
            "/api/v1/dalton/system-jobs/ops-db-backup/run",
            "/api/v1/dalton/system-jobs/data:us_macro_fred/run",
        ):
            resp = client.post(path)
            assert resp.status_code == 404, f"Core POST {path} returned {resp.status_code}"

    def test_readonly_sharing_gets_return_neutral_200_when_disabled_and_writes_stay_404(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Read-only sharing GETs return neutral 200 without touching sharing tables when colleague_sharing is off."""
        from src.dalton import settings as dalton_settings_mod
        from src.server.database import workspace as ws_db_mod

        _clean_cap_env(monkeypatch, app_env="core")
        _install_no_outbound_http_guard(monkeypatch)
        assert has_capability(CapabilityId.COLLEAGUE_SHARING) is False

        async def _forbid_table_read(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("Sharing table helper must not be called when colleague_sharing is off")

        monkeypatch.setattr(sharing_mod, "list_team_workspaces", _forbid_table_read)
        monkeypatch.setattr(sharing_mod, "get_workspace_sharing", _forbid_table_read)
        monkeypatch.setattr(sharing_mod, "get_user_cos_sharing", _forbid_table_read)
        monkeypatch.setattr(dalton_settings_mod, "is_dalton_auth_enabled", lambda: False)
        monkeypatch.setattr(dalton_settings_mod, "is_dalton_supabase_auth_enabled", lambda: False)

        async def _fake_is_admin(_uid: str, **_kw: Any) -> bool:
            return False

        monkeypatch.setattr(access_tiers_mod, "is_admin_user", _fake_is_admin)

        workspaces_by_id: dict[str, dict[str, Any]] = {
            "ws-own": {"workspace_id": "ws-own", "user_id": "test-user-1", "status": "running"},
            "ws-home": {
                "workspace_id": "ws-home",
                "user_id": "test-user-1",
                "status": "running",
                "is_home": True,
            },
            "ws-other": {"workspace_id": "ws-other", "user_id": "other-user-2", "status": "running"},
        }

        async def _fake_get_workspace(ws_id: str) -> dict[str, Any] | None:
            return workspaces_by_id.get(ws_id)

        monkeypatch.setattr(ws_db_mod, "get_workspace", _fake_get_workspace)

        client = TestClient(_make_dalton_test_app("test-user-1"))

        # 0. DALTON_ENABLED=false overrides repo default YAML and makes all 3 GETs return 404
        for env_name in ("core", "dalton"):
            _clean_cap_env(monkeypatch, app_env=env_name)
            monkeypatch.setenv("DALTON_ENABLED", "false")
            for path in (
                "/api/v1/dalton/workspaces/team",
                "/api/v1/dalton/workspaces/ws-own/sharing",
                "/api/v1/dalton/sharing/user-settings",
            ):
                resp_disabled = client.get(path)
                assert resp_disabled.status_code == 404, (
                    f"Expected 404 for GET {path} when DALTON_ENABLED=false ({env_name}), got {resp_disabled.status_code}"
                )
                assert resp_disabled.json()["detail"] == "Dalton mode disabled"

        # Restore Core with explicit DALTON_ENABLED=true and colleague_sharing off -> 200 neutral
        _clean_cap_env(monkeypatch, app_env="core")
        monkeypatch.setenv("DALTON_ENABLED", "true")
        assert has_capability(CapabilityId.COLLEAGUE_SHARING) is False

        # 1. GET /workspaces/team -> 200 neutral (non-Supabase -> caller_tier="internal")
        resp_team = client.get("/api/v1/dalton/workspaces/team")
        assert resp_team.status_code == 200, resp_team.text
        assert resp_team.json() == {
            "members": [],
            "caller_tier": "internal",
            "colleague_dispatch_enabled": False,
        }

        # 2. GET /workspaces/{id}/sharing -> 200 neutral for own workspace & own Home, 404 for others/missing
        resp_own = client.get("/api/v1/dalton/workspaces/ws-own/sharing")
        assert resp_own.status_code == 200, resp_own.text
        assert resp_own.json() == {
            "workspace_id": "ws-own",
            "cos_access": "hidden",
            "web_access": "hidden",
            "is_home": False,
            "can_edit": False,
            "owner_external": False,
            "colleague_dispatch_enabled": False,
            "updated_by": None,
            "updated_at": None,
        }

        resp_home = client.get("/api/v1/dalton/workspaces/ws-home/sharing")
        assert resp_home.status_code == 200, resp_home.text
        assert resp_home.json()["is_home"] is True
        assert resp_home.json()["can_edit"] is False

        resp_other = client.get("/api/v1/dalton/workspaces/ws-other/sharing")
        assert resp_other.status_code == 404
        assert resp_other.json()["detail"] == "Workspace not found"

        resp_missing = client.get("/api/v1/dalton/workspaces/ws-missing/sharing")
        assert resp_missing.status_code == 404
        assert resp_missing.json()["detail"] == "Workspace not found"

        # 3. GET /sharing/user-settings -> 200 neutral (non-Supabase -> caller_tier="internal")
        resp_user = client.get("/api/v1/dalton/sharing/user-settings")
        assert resp_user.status_code == 200, resp_user.text
        assert resp_user.json() == {
            "user_id": "test-user-1",
            "cos_rw_enabled": False,
            "cos_access": "hidden",
            "can_edit": False,
            "caller_tier": "internal",
            "colleague_dispatch_enabled": False,
            "updated_at": None,
        }

        # 4. Multi-user auth (Supabase or local) enabled while colleague_sharing is off -> caller_tier resolved via get_user_tier
        monkeypatch.setattr(dalton_settings_mod, "is_dalton_auth_enabled", lambda: True)
        monkeypatch.setattr(dalton_settings_mod, "is_dalton_supabase_auth_enabled", lambda: True)

        async def _fake_require_team_reader(_uid: str) -> None:
            return None

        async def _fake_get_user_tier(_uid: str) -> str:
            return "external"

        monkeypatch.setattr(sharing_mod, "require_team_reader", _fake_require_team_reader)
        monkeypatch.setattr(access_tiers_mod, "get_user_tier", _fake_get_user_tier)

        resp_team_sb = client.get("/api/v1/dalton/workspaces/team")
        assert resp_team_sb.status_code == 200
        assert resp_team_sb.json() == {
            "members": [],
            "caller_tier": "external",
            "colleague_dispatch_enabled": False,
        }

        resp_user_sb = client.get("/api/v1/dalton/sharing/user-settings")
        assert resp_user_sb.status_code == 200
        assert resp_user_sb.json()["caller_tier"] == "external"
        assert resp_user_sb.json()["can_edit"] is False
        assert resp_user_sb.json()["colleague_dispatch_enabled"] is False

        # 5. Write endpoints remain 404 when colleague_sharing is off
        resp_put_ws = client.put(
            "/api/v1/dalton/workspaces/ws-own/sharing",
            json={"web_access": "ro"},
        )
        assert resp_put_ws.status_code == 404

        resp_put_user = client.put(
            "/api/v1/dalton/sharing/user-settings",
            json={"cos_rw_enabled": True},
        )
        assert resp_put_user.status_code == 404

        # 6. When colleague_sharing is enabled, all 3 GETs preserve normal sharing reads
        _clean_cap_env(monkeypatch, app_env="dalton")
        monkeypatch.setattr(dalton_settings_mod, "is_dalton_auth_enabled", lambda: False)
        monkeypatch.setattr(dalton_settings_mod, "is_dalton_supabase_auth_enabled", lambda: False)
        monkeypatch.setattr(dalton_settings_mod, "is_colleague_dispatch_enabled", lambda: True)

        async def _fake_list_team(_uid: str) -> list[dict[str, Any]]:
            return [{"user_id": "u-2", "workspaces": []}]

        async def _fake_get_ws_sharing(ws_id: str) -> dict[str, Any]:
            return {
                "workspace_id": ws_id,
                "cos_access": "ro",
                "web_access": "rw",
                "updated_by": "test-user-1",
                "updated_at": None,
            }

        async def _fake_get_user_cos(_uid: str) -> dict[str, Any]:
            return {
                "user_id": _uid,
                "cos_rw_enabled": True,
                "cos_access": "rw",
                "updated_at": None,
            }

        monkeypatch.setattr(sharing_mod, "list_team_workspaces", _fake_list_team)
        monkeypatch.setattr(sharing_mod, "get_workspace_sharing", _fake_get_ws_sharing)
        monkeypatch.setattr(sharing_mod, "get_user_cos_sharing", _fake_get_user_cos)

        resp_team_on = client.get("/api/v1/dalton/workspaces/team")
        assert resp_team_on.status_code == 200
        assert resp_team_on.json()["members"] == [{"user_id": "u-2", "workspaces": []}]
        assert resp_team_on.json()["colleague_dispatch_enabled"] is True

        resp_ws_on = client.get("/api/v1/dalton/workspaces/ws-own/sharing")
        assert resp_ws_on.status_code == 200
        assert resp_ws_on.json()["web_access"] == "rw"
        assert resp_ws_on.json()["can_edit"] is True

        resp_user_on = client.get("/api/v1/dalton/sharing/user-settings")
        assert resp_user_on.status_code == 200
        assert resp_user_on.json()["cos_rw_enabled"] is True
        assert resp_user_on.json()["can_edit"] is True

    def test_capabilities_endpoint_in_core_and_everflow(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client = TestClient(_make_dalton_test_app())

        _clean_cap_env(monkeypatch, app_env="core")
        resp = client.get("/api/v1/dalton/capabilities")
        assert resp.status_code == 200
        body = resp.json()
        assert body["profile"] == "core"
        assert body["capabilities"] == ["company_wiki", "upstream_research_skills"]
        assert body["brand_name"] == "Dalton"
        assert body["brand"] == {"name": "Dalton"}
        assert body["fingerprint"] == capabilities_fingerprint()

        monkeypatch.setenv("BRAND_NAME", "Acme Research")
        resp_brand = client.get("/api/v1/dalton/capabilities")
        assert resp_brand.status_code == 200
        assert resp_brand.json()["brand_name"] == "Acme Research"
        assert resp_brand.json()["brand"] == {"name": "Acme Research"}

        _clean_cap_env(monkeypatch, app_env="dalton")
        resp_ef = client.get("/api/v1/dalton/capabilities")
        assert resp_ef.status_code == 200
        ef_body = resp_ef.json()
        assert ef_body["profile"] == "everflow"
        assert ef_body["brand_name"] == "Everflow"
        assert "researchdata_bridge" in ef_body["capabilities"]
        assert "channel_gateway" in ef_body["capabilities"]
        assert "transcription" not in ef_body["capabilities"]

    def test_global_search_preserves_document_search_in_core(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """GET /api/v1/dalton/search remains available in Core for personal memo & workspace file search."""
        _clean_cap_env(monkeypatch, app_env="core")
        assert has_capability(CapabilityId.CONVERSATION_ARCHIVE) is False

        observed: list[dict[str, Any]] = []

        async def _fake_global_search(
            user_id: str,
            query: str,
            limit: int = 20,
            *,
            workspace_id: str | None = None,
            include_content: bool = True,
            conn: Any = None,
        ) -> dict[str, Any]:
            observed.append(
                {
                    "user_id": user_id,
                    "query": query,
                    "include_content": include_content,
                }
            )
            return {
                "documents": [{"kind": "memo", "memo_key": "nvda.md", "title": "NVDA notes"}],
            }

        spy_search = create_autospec(search_db_mod.global_search, side_effect=_fake_global_search)
        monkeypatch.setattr(search_db_mod, "global_search", spy_search)

        client = TestClient(_make_dalton_test_app())
        resp = client.get("/api/v1/dalton/search?q=NVDA")
        assert resp.status_code == 200
        assert observed == [{"user_id": "test-user-1", "query": "NVDA", "include_content": True}]
        body = resp.json()
        assert "conversations" not in body
        assert len(body["documents"]) == 1

        resp_off = client.get("/api/v1/dalton/search?q=NVDA&include_content=false")
        assert resp_off.status_code == 200
        assert observed[-1]["include_content"] is False


# ---------------------------------------------------------------------------
# 4. Anti-leakage gate #3: src/server/app/setup.py background loops (full AST)
# ---------------------------------------------------------------------------


def _scan_setup_py_background_loops_full() -> list[tuple[int, str]]:
    """AST-scan ALL of ``src/server/app/setup.py`` (inside & outside ``lifespan``) without deduplicating."""
    tree = ast.parse(SETUP_PY_PATH.read_text(encoding="utf-8"))
    found: list[tuple[int, str]] = []
    alias_map = {
        "scanner": "RecoveryScanner",
        "restart_drain": "restart_drain",
        "ws": "MarketDataFeed",
        "automation_scheduler": "AutomationScheduler",
        "price_monitor": "PriceMonitorService",
        "insight_service_inst": "InsightService",
        "news_refresh": "NewsRefreshService",
        "provenance_gc": "ProvenanceGCService",
        "setup_settings": "SetupSettings",
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute) and node.func.attr == "create_task":
            task_name: str | None = None
            for kw in node.keywords:
                if (
                    kw.arg == "name"
                    and isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, str)
                ):
                    task_name = kw.value.value
            found.append((node.lineno, task_name or f"<unnamed_task@L{node.lineno}>"))
        elif isinstance(node.func, ast.Name) and node.func.id == "start_sweeper":
            found.append((node.lineno, "IdleCompactionSweeper"))
        elif isinstance(node.func, ast.Name) and node.func.id == "start_mcp_builtin_reconnect_task":
            found.append((node.lineno, "mcp-builtin-reconnect"))
        elif isinstance(node.func, ast.Attribute) and node.func.attr == "start":
            target = node.func.value
            if isinstance(target, ast.Call) and isinstance(target.func, ast.Attribute):
                if isinstance(target.func.value, ast.Name):
                    found.append((node.lineno, target.func.value.id))
                else:
                    found.append((node.lineno, ast.unparse(target.func.value)))
            elif isinstance(target, ast.Call) and isinstance(target.func, ast.Name):
                if target.func.id == "_background_singleton":
                    found.append((node.lineno, "RedisBackgroundSingletons"))
                else:
                    found.append((node.lineno, target.func.id))
            elif isinstance(target, ast.Name):
                found.append((node.lineno, alias_map.get(target.id, f"{target.id}@L{node.lineno}")))
    return sorted(found)


class TestSetupBackgroundLoopsGate:
    def test_every_background_loop_in_setup_py_is_registered_and_non_duplicated(self) -> None:
        discovered_sites = _scan_setup_py_background_loops_full()
        assert discovered_sites

        seen: dict[str, list[int]] = {}
        for lineno, name in discovered_sites:
            seen.setdefault(name, []).append(lineno)

        duplicates = {k: v for k, v in seen.items() if len(v) > 1}
        assert not duplicates, f"Duplicate background loop launch sites in setup.py: {duplicates}"

        registered = set(BACKGROUND_LOOP_REGISTRY.keys())
        discovered_names = set(seen.keys())
        unregistered = sorted(discovered_names - registered)
        assert not unregistered, (
            "Unregistered background loop(s) in src/server/app/setup.py — register each in "
            "src/dalton/capabilities.py::BACKGROUND_LOOP_REGISTRY: " + ", ".join(unregistered)
        )
        stale = sorted(registered - discovered_names)
        assert not stale, f"Stale entry(ies) in BACKGROUND_LOOP_REGISTRY: {', '.join(stale)}"

        # Cross-check setup.py startup guards against capability-gated loop registrations
        setup_source = SETUP_PY_PATH.read_text(encoding="utf-8")
        assert "if is_transcription_reconciliation_enabled():" in setup_source
        assert "if is_data_jobs_scheduler_enabled():" in setup_source
        assert "start_mcp_builtin_reconnect_task(logger)" in setup_source
        assert 'if is_feature_enabled_system("drive"):' in setup_source

    def test_background_loop_gates_follow_profile_capabilities(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Core: data_jobs, default transcription reconcile, and researchdata MCP reconnect all off
        _clean_cap_env(monkeypatch, app_env="core")
        monkeypatch.setattr(
            svc_transcriptions,
            "is_transcription_storage_configured",
            create_autospec(
                transcription_storage_mod.is_transcription_storage_configured,
                return_value=True,
            ),
        )
        assert is_data_jobs_scheduler_enabled() is False
        assert svc_transcriptions.is_transcription_reconciliation_enabled() is False
        assert filter_reconnectable_builtin_mcp({"researchdata"}) == set()
        assert filter_reconnectable_builtin_mcp({"researchdata", "firecrawl"}) == {"firecrawl"}

        # Batch 2: enabling transcription + storage in Core activates reconciliation without bridge
        monkeypatch.setenv("DALTON_TRANSCRIPTION_ENABLED", "1")
        assert svc_transcriptions.is_transcription_reconciliation_enabled() is True
        monkeypatch.setenv("DALTON_CAP_TRANSCRIPTION", "false")
        assert svc_transcriptions.is_transcription_reconciliation_enabled() is False

        # Everflow: disabling each loop's registered capability stops that loop
        _enable_all_capabilities(monkeypatch)
        assert svc_transcriptions.is_transcription_reconciliation_enabled() is True
        monkeypatch.setenv("DALTON_CAP_TRANSCRIPTION", "false")
        assert svc_transcriptions.is_transcription_reconciliation_enabled() is False

        _enable_all_capabilities(monkeypatch)
        assert is_data_jobs_scheduler_enabled() is True
        monkeypatch.setenv("DALTON_CAP_DATA_JOBS", "false")
        assert is_data_jobs_scheduler_enabled() is False

    @pytest.mark.asyncio
    async def test_mcp_builtin_reconnect_only_spawns_tasks_for_enabled_servers(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 1 (codex high 1, grok 3): when researchdata + firecrawl both fail in Core, only firecrawl reconnects."""
        rd_cfg = MCPServerConfig(
            name="researchdata",
            transport="http",
            url="http://127.0.0.1:8960/mcp",
            enabled=True,
        )
        fc_cfg = MCPServerConfig(
            name="firecrawl",
            transport="http",
            url="https://mcp.firecrawl.dev/v2/mcp",
            enabled=True,
        )
        core_cfg = create_autospec(CoreConfig, instance=True)
        core_cfg.mcp = MCPConfig(servers=[rd_cfg, fc_cfg])
        fake_reg = create_autospec(MCPRegistry, instance=True)
        fake_reg.config = core_cfg
        fake_reg.failed_builtin_remote = {"researchdata", "firecrawl"}

        reconnected: list[str] = []

        async def _fake_reconnect_one(cfg: MCPServerConfig) -> None:
            reconnected.append(cfg.name)

        monkeypatch.setattr(
            mcp_registry_mod,
            "get_global_registry",
            create_autospec(mcp_registry_mod.get_global_registry, return_value=fake_reg),
        )
        monkeypatch.setattr(
            mcp_registry_mod,
            "_reconnect_one",
            create_autospec(mcp_registry_mod._reconnect_one, side_effect=_fake_reconnect_one),
        )

        # Core: both failed -> task starts, ONLY firecrawl is reconnected (never researchdata)
        _clean_cap_env(monkeypatch, app_env="core")
        task = start_mcp_builtin_reconnect_task(logging.getLogger("test.reconnect"))
        assert task is not None
        assert task.get_name() == "mcp-builtin-reconnect"
        await task
        assert reconnected == ["firecrawl"]

        # Core: calling reconnect_builtin_remote() directly also skips researchdata
        reconnected.clear()
        await mcp_registry_mod.reconnect_builtin_remote()
        assert reconnected == ["firecrawl"]

        # Core: only researchdata failed -> no task created at all
        fake_reg.failed_builtin_remote = {"researchdata"}
        assert start_mcp_builtin_reconnect_task(logging.getLogger("test.reconnect")) is None

        # Everflow: both failed -> both researchdata and firecrawl reconnect
        _clean_cap_env(monkeypatch, app_env="dalton")
        fake_reg.failed_builtin_remote = {"researchdata", "firecrawl"}
        reconnected.clear()
        ef_task = start_mcp_builtin_reconnect_task(logging.getLogger("test.reconnect"))
        assert ef_task is not None
        await ef_task
        assert sorted(reconnected) == ["firecrawl", "researchdata"]

    @pytest.mark.asyncio
    async def test_mcp_builtin_reconnect_preserves_whitespace_server_names(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Round 3 Item 5 (codex new 2): custom server names with leading/trailing whitespace still reconnect."""
        ws_cfg = MCPServerConfig(
            name="custom remote ",
            transport="http",
            url="https://example.invalid/mcp",
            enabled=True,
        )
        rd_cfg = MCPServerConfig(
            name="researchdata",
            transport="http",
            url="http://127.0.0.1:8960/mcp",
            enabled=True,
        )
        core_cfg = create_autospec(CoreConfig, instance=True)
        core_cfg.mcp = MCPConfig(servers=[ws_cfg, rd_cfg])
        fake_reg = create_autospec(MCPRegistry, instance=True)
        fake_reg.config = core_cfg
        fake_reg.failed_builtin_remote = {"custom remote ", "researchdata"}

        reconnected: list[str] = []

        async def _fake_reconnect_one(cfg: MCPServerConfig) -> None:
            reconnected.append(cfg.name)

        monkeypatch.setattr(
            mcp_registry_mod,
            "get_global_registry",
            create_autospec(mcp_registry_mod.get_global_registry, return_value=fake_reg),
        )
        monkeypatch.setattr(
            mcp_registry_mod,
            "_reconnect_one",
            create_autospec(mcp_registry_mod._reconnect_one, side_effect=_fake_reconnect_one),
        )

        _clean_cap_env(monkeypatch, app_env="core")
        assert filter_reconnectable_builtin_mcp({"custom remote ", "researchdata"}) == {"custom remote "}
        assert filter_reconnect_targets({"custom remote ", "researchdata"}, frozenset({"custom remote "})) == {
            "custom remote "
        }

        task = start_mcp_builtin_reconnect_task(logging.getLogger("test.reconnect.ws"))
        assert task is not None
        await task
        assert reconnected == ["custom remote "]

    @pytest.mark.asyncio
    async def test_lifespan_actually_starts_or_skips_capability_gated_background_loops(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Round 3 Item 3 (codex med 6): execute real setup.lifespan and capture actual asyncio.create_task launches."""
        # A single worker skips the multi-worker writer guard this test does not set up.
        monkeypatch.delenv("LANGALPHA_WORKERS", raising=False)
        # Core installs sign in with local accounts, whose startup check needs a signing secret.
        monkeypatch.setenv("JWT_SIGNING_SECRET", "test-signing-secret-0123456789abcdef0123456789")
        monkeypatch.setenv("DALTON_TRANSCRIPTION_TICKET_SECRET", "test-ticket-secret-0123456789abcdef0123456789")
        fake_conn = create_autospec(psycopg.AsyncConnection, instance=True)

        @asynccontextmanager
        async def _pool_conn_ctx():
            yield fake_conn

        fake_pool = create_autospec(AsyncConnectionPool, instance=True)
        fake_pool._conninfo = "postgresql://u:p@127.0.0.1:5432/testdb"
        fake_pool.connection.side_effect = _pool_conn_ctx

        monkeypatch.setattr(
            db_pool_mod,
            "get_or_create_pool",
            create_autospec(db_pool_mod.get_or_create_pool, return_value=fake_pool),
        )
        monkeypatch.setattr(
            user_db_mod,
            "get_user",
            create_autospec(user_db_mod.get_user, return_value={"name": "Local User"}),
        )
        monkeypatch.setattr(
            retired_names_mod,
            "rename_retired_names",
            create_autospec(retired_names_mod.rename_retired_names, return_value=None),
        )
        monkeypatch.setattr(
            redis_cache_mod,
            "init_cache",
            create_autospec(redis_cache_mod.init_cache, return_value=None),
        )
        monkeypatch.setattr(
            redis_cache_mod,
            "close_cache",
            create_autospec(redis_cache_mod.close_cache, return_value=None),
        )
        monkeypatch.setattr(
            ptc_config_mod,
            "load_from_files",
            create_autospec(
                ptc_config_mod.load_from_files,
                side_effect=FileNotFoundError("skip full PTC init in unit test"),
            ),
        )
        monkeypatch.setattr(
            jwt_bearer_mod,
            "warm_jwks",
            create_autospec(jwt_bearer_mod.warm_jwks, return_value=None),
        )
        monkeypatch.setattr(
            oauth_resource_mod,
            "warm_oauth_resource_keys",
            create_autospec(oauth_resource_mod.warm_oauth_resource_keys, return_value=None),
        )
        monkeypatch.setattr(
            brand_icons_mod,
            "stop_refreshes",
            create_autospec(brand_icons_mod.stop_refreshes, return_value=None),
        )
        monkeypatch.setattr(
            restart_drain_mod,
            "start",
            create_autospec(restart_drain_mod.start, return_value=None),
        )
        monkeypatch.setattr(
            restart_drain_mod,
            "stop",
            create_autospec(restart_drain_mod.stop, return_value=None),
        )
        monkeypatch.setattr(
            heap_settle_mod,
            "run",
            create_autospec(heap_settle_mod.run, return_value=None),
        )
        monkeypatch.setattr(
            gc,
            "freeze",
            create_autospec(gc.freeze, return_value=None),
        )
        monkeypatch.setattr(
            svc_transcriptions,
            "is_transcription_storage_configured",
            create_autospec(
                transcription_storage_mod.is_transcription_storage_configured,
                return_value=True,
            ),
        )
        monkeypatch.setattr(
            server_setup_mod,
            "is_brokerage_marks_warm_on_startup_enabled",
            create_autospec(
                server_setup_mod.is_brokerage_marks_warm_on_startup_enabled,
                return_value=False,
            ),
        )

        fake_reg = create_autospec(MCPRegistry, instance=True)
        fake_reg.failed_builtin_remote = {"researchdata"}
        monkeypatch.setattr(
            mcp_registry_mod,
            "get_global_registry",
            create_autospec(mcp_registry_mod.get_global_registry, return_value=fake_reg),
        )

        created_tasks: list[str] = []

        def _capture_create_task(coro: Any, *, name: str | None = None, context: Any = None) -> Any:
            created_tasks.append(name or "")
            if inspect.iscoroutine(coro):
                coro.close()
            fake_task = create_autospec(asyncio.Task, instance=True)
            fake_task.get_name.return_value = name or ""
            return fake_task

        monkeypatch.setattr(
            asyncio,
            "create_task",
            create_autospec(asyncio.create_task, side_effect=_capture_create_task),
        )

        async def _fake_gather(*aws: Any, return_exceptions: bool = False) -> list[Any]:
            return []

        monkeypatch.setattr(
            asyncio,
            "gather",
            create_autospec(asyncio.gather, side_effect=_fake_gather),
        )

        async def _run_lifespan() -> list[str]:
            created_tasks.clear()
            monkeypatch.setenv("DALTON_HEALTH_ON_STARTUP", "0")
            async with server_setup_mod.lifespan(FastAPI()):
                pass
            return list(created_tasks)

        # 1) Everflow all enabled -> all 3 capability-gated background loops launch; DriveTrashSweep stays off (drive feature default off)
        _enable_all_capabilities(monkeypatch)
        names_all_on = await _run_lifespan()
        assert "dalton-transcription-reconcile" in names_all_on
        assert "dalton-data-task-scheduler" in names_all_on
        assert "mcp-builtin-reconnect" in names_all_on
        assert "drive_trash_sweep" not in names_all_on

        # 2) Disable TRANSCRIPTION only -> transcription reconcile does NOT launch
        _enable_all_capabilities(monkeypatch)
        monkeypatch.setenv("DALTON_CAP_TRANSCRIPTION", "false")
        names_no_asr = await _run_lifespan()
        assert "dalton-transcription-reconcile" not in names_no_asr
        assert "dalton-data-task-scheduler" in names_no_asr
        assert "mcp-builtin-reconnect" in names_no_asr

        # 3) Disable DATA_JOBS only -> data task scheduler does NOT launch
        _enable_all_capabilities(monkeypatch)
        monkeypatch.setenv("DALTON_CAP_DATA_JOBS", "false")
        names_no_dj = await _run_lifespan()
        assert "dalton-data-task-scheduler" not in names_no_dj
        assert "dalton-transcription-reconcile" in names_no_dj
        assert "mcp-builtin-reconnect" in names_no_dj

        # 4) Disable RESEARCHDATA_BRIDGE only -> researchdata-only mcp-builtin-reconnect does NOT launch;
        #    TRANSCRIPTION is decoupled from RESEARCHDATA_BRIDGE (§6.3), so transcription reconcile still launches.
        _enable_all_capabilities(monkeypatch)
        monkeypatch.setenv("DALTON_CAP_RESEARCHDATA_BRIDGE", "false")
        names_no_bridge = await _run_lifespan()
        assert "mcp-builtin-reconnect" not in names_no_bridge
        assert "dalton-transcription-reconcile" in names_no_bridge
        assert "dalton-data-task-scheduler" in names_no_bridge

        # 5) Core profile (default) -> none of the 3 launch, and DriveTrashSweep stays off
        _clean_cap_env(monkeypatch, app_env="core")
        names_core = await _run_lifespan()
        assert "dalton-transcription-reconcile" not in names_core
        assert "dalton-data-task-scheduler" not in names_core
        assert "mcp-builtin-reconnect" not in names_core
        assert "drive_trash_sweep" not in names_core

        # 6) Core profile with explicit transcription enabled + storage -> only transcription reconcile launches (§6.3)
        monkeypatch.setenv("DALTON_TRANSCRIPTION_ENABLED", "1")
        names_core_asr = await _run_lifespan()
        assert "dalton-transcription-reconcile" in names_core_asr
        assert "dalton-data-task-scheduler" not in names_core_asr
        assert "mcp-builtin-reconnect" not in names_core_asr
        monkeypatch.setenv("DALTON_CAP_TRANSCRIPTION", "false")
        names_core_asr_off = await _run_lifespan()
        assert "dalton-transcription-reconcile" not in names_core_asr_off


# ---------------------------------------------------------------------------
# 5. Messaging tools, individual channels, ingest, transcript health, data_jobs
# ---------------------------------------------------------------------------


class TestBackendCapabilityPruning:
    @pytest.mark.asyncio
    async def test_generic_messaging_tools_and_gateway_request_respect_channel_gateway_cap(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 2 (codex high 2): send_message, list_message_targets, and gateway_request respect CHANNEL_GATEWAY."""
        _clean_cap_env(monkeypatch, app_env="dalton")
        monkeypatch.setattr(app_env_mod, "CHANNEL_GATEWAY_URL", "http://127.0.0.1:8962")
        monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "svc-token")

        # Enabled in Everflow: mounts both tools
        assert messaging_tools_mod.messaging_enabled() is True
        analyst_tools = {t.name for t in messaging_tools_mod.build_messaging_tools("analyst")}
        assert analyst_tools == {"send_message", "list_message_targets"}

        # Disable CHANNEL_GATEWAY explicitly while URL + token remain configured
        monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "false")
        http_guard = _install_no_outbound_http_guard(monkeypatch)
        assert messaging_tools_mod.messaging_enabled() is False
        assert messaging_tools_mod.build_messaging_tools("analyst") == []
        assert messaging_tools_mod.build_messaging_tools("chief_of_staff") == []

        with pytest.raises(messaging_tools_mod.GatewayError) as exc_info:
            await messaging_tools_mod.gateway_request(
                "GET",
                "/internal/targets",
                user_id="u-1",
                timeout=httpx.Timeout(5.0),
            )
        assert exc_info.value.delivered_unknown is False
        assert http_guard.call_count == 0

    @pytest.mark.asyncio
    async def test_single_channel_disabled_blocks_bind_code_claim_and_bridge_send(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 3 (codex medium 3): disabling channel_feishu alone blocks Feishu bind codes, claims, and bridge sends."""
        _clean_cap_env(monkeypatch, app_env="dalton")
        monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "false")
        monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "s" * 40)
        http_guard = _install_no_outbound_http_guard(monkeypatch)

        # 1) POST /channels/bind-codes rejects feishu with 404
        client = TestClient(_make_dalton_test_app())
        resp_bind = client.post("/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"})
        assert resp_bind.status_code == 404

        # 2) POST /channels/internal/bind-code/consume rejects feishu bind with 404
        resp_consume = client.post(
            "/api/v1/dalton/channels/internal/bind-code/consume",
            headers={"X-Service-Token": "s" * 40},
            json={
                "action": "bind",
                "platform": "feishu",
                "platform_user_id": "ou_1",
                "code": "DLT-AAAA-BBBB",
            },
        )
        assert resp_consume.status_code == 404

        # 3) post_bridge_notify and channel_transport refuse feishu target without HTTP call
        res_bridge = await dispatch_mod.post_bridge_notify(["feishu:user:ou_1"], "hello")
        assert res_bridge["ok"] is False
        assert res_bridge["error_code"] == "capability_disabled"

        res_gw = await transport_mod.post_automation_gateway_notify(
            "00000000-0000-0000-0000-000000000001",
            target="feishu:user:ou_1",
        )
        assert res_gw["ok"] is False
        assert res_gw["error_code"] == "capability_disabled"

        # 4) on_automation_settled strips disabled feishu target BEFORE claiming
        claimed: list[tuple[str, str]] = []

        async def _fake_claim(
            execution_id: str,
            channel: str,
            target: str,
            **kwargs: Any,
        ) -> bool:
            claimed.append((channel, target))
            return True

        async def _fake_post(
            targets: list[str],
            text: str,
            card: dict[str, Any] | None = None,
            **kwargs: Any,
        ) -> dict[str, Any]:
            return {
                "ok": True,
                "results": [{"target": t, "ok": True} for t in targets],
            }

        async def _fake_mark(*args: Any, **kwargs: Any) -> None:
            return None

        sent_only_feishu = await dispatch_mod.on_automation_settled(
            execution_id="exec-1",
            automation={
                "name": "NVDA 每日研报",
                "automation_id": "auto-1",
                "user_id": "user-1",
            },
            final_text="summary",
            resolve_enabled_fn=create_autospec(dispatch_mod.resolve_dalton_notify_enabled, return_value=True),
            resolve_overrides_fn=create_autospec(dispatch_mod.resolve_dalton_notify_overrides, return_value={}),
            resolve_targets_fn=create_autospec(
                dispatch_mod.resolve_dalton_notify_targets,
                return_value=["feishu:user:ou_1"],
            ),
            resolve_routes_fn=create_autospec(
                dispatch_mod.resolve_dalton_notify_routes,
                return_value={"automation:auto-1": ["feishu:user:ou_1"]},
            ),
            is_admin_fn=create_autospec(dispatch_mod._default_notify_admin, return_value=False),
            claim_target_fn=create_autospec(dispatch_mod.claim_target_delivery, side_effect=_fake_claim),
            mark_target_fn=create_autospec(dispatch_mod.mark_target_delivery, side_effect=_fake_mark),
            post_notify_fn=create_autospec(dispatch_mod.post_bridge_notify, side_effect=_fake_post),
            get_verdict_fn=create_autospec(dispatch_mod.get_verdict_for_execution, return_value=None),
        )
        assert sent_only_feishu is False
        assert claimed == []

        sent_mixed = await dispatch_mod.on_automation_settled(
            execution_id="exec-2",
            automation={
                "name": "NVDA 每日研报",
                "automation_id": "auto-1",
                "user_id": "user-1",
            },
            final_text="summary",
            resolve_enabled_fn=create_autospec(dispatch_mod.resolve_dalton_notify_enabled, return_value=True),
            resolve_overrides_fn=create_autospec(dispatch_mod.resolve_dalton_notify_overrides, return_value={}),
            resolve_targets_fn=create_autospec(
                dispatch_mod.resolve_dalton_notify_targets,
                return_value=["feishu:user:ou_1", "discord:user:999"],
            ),
            resolve_routes_fn=create_autospec(
                dispatch_mod.resolve_dalton_notify_routes,
                return_value={"automation:auto-1": ["feishu:user:ou_1", "discord:user:999"]},
            ),
            is_admin_fn=create_autospec(dispatch_mod._default_notify_admin, return_value=False),
            claim_target_fn=create_autospec(dispatch_mod.claim_target_delivery, side_effect=_fake_claim),
            mark_target_fn=create_autospec(dispatch_mod.mark_target_delivery, side_effect=_fake_mark),
            post_notify_fn=create_autospec(dispatch_mod.post_bridge_notify, side_effect=_fake_post),
            get_verdict_fn=create_autospec(dispatch_mod.get_verdict_for_execution, return_value=None),
        )
        assert sent_mixed is True
        assert claimed == [("discord", "discord:user:999")]
        assert http_guard.call_count == 0

    @pytest.mark.asyncio
    async def test_wiki_and_sales_notes_low_level_and_unified_ingest_respect_sub_capabilities(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 4 (codex medium 4): disabling COMPANY_WIKI or SALES_NOTES blocks both low-level helpers and ingest_research."""
        _clean_cap_env(monkeypatch, app_env="dalton")
        monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "admin-tok")
        http_guard = _install_no_outbound_http_guard(monkeypatch)

        # Bridge is ON, disable COMPANY_WIKI only
        monkeypatch.setenv("DALTON_CAP_COMPANY_WIKI", "false")
        code_w, body_w = await wiki_tools_mod.call_bridge_wiki_ingest({"target": "NVDA"})
        assert code_w == 503
        assert body_w["status"] == "capability_disabled"

        # Unified ingest_research routes expert_or_company -> call_bridge_wiki_ingest -> blocked
        monkeypatch.setattr(
            ingest_tools_mod,
            "_require_internal_ingest_caller",
            create_autospec(
                ingest_tools_mod._require_internal_ingest_caller,
                return_value=("user-1", None),
            ),
        )
        monkeypatch.setattr(
            ingest_tools_mod,
            "_ingest_workspace_identity",
            create_autospec(
                ingest_tools_mod._ingest_workspace_identity,
                return_value=("ws-1", "th-1", None),
            ),
        )
        monkeypatch.setattr(
            ingest_tools_mod,
            "get_workspace_auto_ingest",
            create_autospec(ingest_tools_mod.get_workspace_auto_ingest, return_value=False),
        )

        unified_tool = ingest_tools_mod.build_ingest_research_tool(allow_home_workspace=True)
        res_wiki_raw = await unified_tool.ainvoke(
            {
                "speaker": "expert_or_company",
                "target_type": "company",
                "target": "NVDA",
                "content_type": "expert_call",
                "date": "2026-11-20",
                "content": "Expert call note body",
                "confirm": False,
            },
            config={"configurable": {"user_id": "user-1", "workspace_id": "ws-1"}},
        )
        res_wiki = json.loads(res_wiki_raw)
        assert res_wiki["ok"] is False
        assert res_wiki["status"] == "capability_disabled"

        # Now disable SALES_NOTES only (bridge still ON)
        monkeypatch.delenv("DALTON_CAP_COMPANY_WIKI", raising=False)
        monkeypatch.setenv("DALTON_CAP_SALES_NOTES", "false")
        code_s, body_s = await ingest_tools_mod.call_bridge_sales_notes_ingest({"title": "Note"})
        assert code_s == 503
        assert body_s["status"] == "capability_disabled"

        res_sales_raw = await unified_tool.ainvoke(
            {
                "speaker": "sell_side",
                "institution": "BrokerX",
                "title": "Morning note",
                "content": "Sell-side commentary",
                "confirm": False,
            },
            config={"configurable": {"user_id": "user-1", "workspace_id": "ws-1"}},
        )
        res_sales = json.loads(res_sales_raw)
        assert res_sales["ok"] is False
        assert res_sales["status"] == "capability_disabled"
        assert http_guard.call_count == 0

    @pytest.mark.asyncio
    async def test_legacy_data_jobs_env_only_pauses_scheduler_while_cap_disables_feature(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 8 (codex medium 1): distinguish DALTON_DATA_JOBS_ENABLED=0/'' vs DALTON_CAP_DATA_JOBS=false and keep internal usage open."""
        client = TestClient(_make_dalton_test_app())

        # Mode A: Everflow + DALTON_DATA_JOBS_ENABLED=0 or "" -> scheduler off, feature & routes stay on
        for raw_val in ("0", ""):
            _clean_cap_env(monkeypatch, app_env="dalton")
            monkeypatch.setenv("DALTON_DATA_JOBS_ENABLED", raw_val)
            assert is_data_jobs_scheduler_enabled() is False
            assert has_capability(CapabilityId.DATA_JOBS) is True

            # Internal data-task routes are NOT 404 (they proceed to auth -> 401 without service token)
            resp_llm = client.post("/api/v1/dalton/internal/llm/complete", json={"model": "x", "user_prompt": "hi"})
            assert resp_llm.status_code != 404
            resp_plan = client.post(
                "/api/v1/dalton/channels/internal/data-task-notifications/plan",
                json={"run_id": "r1", "target": "feishu:user:ou_1"},
            )
            assert resp_plan.status_code != 404
            resp_usage = client.get("/api/v1/dalton/internal/usage/by-model")
            assert resp_usage.status_code != 404

        # Mode B: DALTON_CAP_DATA_JOBS=false -> scheduler off, feature off, data routes 404, usage route STILL unaffected
        _clean_cap_env(monkeypatch, app_env="dalton")
        monkeypatch.setenv("DALTON_CAP_DATA_JOBS", "false")
        assert is_data_jobs_scheduler_enabled() is False
        assert has_capability(CapabilityId.DATA_JOBS) is False
        assert client.post("/api/v1/dalton/internal/llm/complete", json={"model": "x", "user_prompt": "hi"}).status_code == 404
        assert (
            client.post(
                "/api/v1/dalton/channels/internal/data-task-notifications/plan",
                json={"run_id": "r1", "target": "feishu:user:ou_1"},
            ).status_code
            == 404
        )
        # Model usage summary is independent of data_jobs capability (401 auth check, never 404)
        assert client.get("/api/v1/dalton/internal/usage/by-model").status_code == 401

        # Also verify in Core profile that internal usage stays independent (401, not 404)
        _clean_cap_env(monkeypatch, app_env="core")
        assert client.get("/api/v1/dalton/internal/usage/by-model").status_code == 401

    def test_url_resolvers_return_empty_when_capabilities_disabled(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _clean_cap_env(monkeypatch, app_env="core")
        assert get_dalton_researchdata_url() == ""
        assert get_dalton_bridge_base_url() == ""
        assert get_dalton_channel_gateway_url() == ""
        assert notify_via_gateway_enabled() is False
        assert cnhk_mod._resolve_bridge_url() == ""
        rd_url, rd_tok, _ = health_mod.resolve_researchdata_endpoint_and_token()
        assert rd_url == ""
        assert rd_tok == ""

        monkeypatch.setenv("DALTON_NOTIFY_VIA_GATEWAY", "1")
        assert notify_via_gateway_enabled() is False

        _clean_cap_env(monkeypatch, app_env="dalton")
        assert ":8960" in get_dalton_bridge_base_url()
        assert ":8962" in get_dalton_channel_gateway_url()
        ef_url, _, _ = health_mod.resolve_researchdata_endpoint_and_token()
        assert ":8960/mcp" in ef_url

    @pytest.mark.asyncio
    async def test_health_checks_probe_only_enabled_sources_and_bind_transcript_to_alphaengine(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 5 (codex medium 5): transcript bound to ALPHAENGINE in both catalog discovery and YAML fallback."""
        # 1) Core mode: open-source company-wiki probed via research-host (never bridge),
        #    and with company_wiki disabled only market_quotes and sec_filings are probed.
        _clean_cap_env(monkeypatch, app_env="core")
        _install_no_outbound_http_guard(monkeypatch)

        bridge_spy = create_autospec(
            health_mod.default_bridge_rpc_call,
            side_effect=AssertionError("Bridge probe must not run in core"),
        )
        web_spy = create_autospec(
            health_mod.default_web_search_probe,
            side_effect=AssertionError("WebSearch probe must not run without search key in core"),
        )
        x_spy = create_autospec(
            health_mod.default_x_search_probe,
            side_effect=AssertionError("x_search probe must not run in core"),
        )
        conv_spy = create_autospec(
            health_mod.default_conversation_probe,
            side_effect=AssertionError("conversation_search probe must not run in core"),
        )
        data_task_spy = create_autospec(
            health_mod.check_data_task_runs_health,
            side_effect=AssertionError("data_tasks health check must not run in core"),
        )
        monkeypatch.setattr(health_mod, "check_data_task_runs_health", data_task_spy)

        market_spy = create_autospec(
            health_mod.default_market_quote_probe,
            return_value={"latest_date": "2026-11-20"},
        )
        sec_spy = create_autospec(
            health_mod.default_sec_filings_probe,
            return_value={"latest_date": "2026-11-19"},
        )
        rh_spy = create_autospec(
            health_mod.default_call_research_host_connector,
            return_value={"ok": True, "results": [{"date": "2026-11-20"}]},
        )

        summary = await health_mod.run_all_health_checks(
            bridge_caller=bridge_spy,
            web_search_prober=web_spy,
            x_search_prober=x_spy,
            market_quote_prober=market_spy,
            sec_filings_prober=sec_spy,
            conversation_prober=conv_spy,
            research_host_caller=rh_spy,
            persist=False,
        )
        assert {r["source_id"] for r in summary["results"]} == {
            "company-wiki",
            "market_quotes",
            "sec_filings",
        }
        assert summary["data_task_health"] is None

        # With company_wiki disabled in Core, research-host is not called either
        monkeypatch.setenv("DALTON_CAP_COMPANY_WIKI", "false")
        rh_never = create_autospec(
            health_mod.default_call_research_host_connector,
            side_effect=AssertionError("research-host probe must not run when company_wiki is disabled"),
        )
        summary_no_wiki = await health_mod.run_all_health_checks(
            bridge_caller=bridge_spy,
            web_search_prober=web_spy,
            x_search_prober=x_spy,
            market_quote_prober=market_spy,
            sec_filings_prober=sec_spy,
            conversation_prober=conv_spy,
            research_host_caller=rh_never,
            persist=False,
        )
        assert {r["source_id"] for r in summary_no_wiki["results"]} == {"market_quotes", "sec_filings"}
        monkeypatch.delenv("DALTON_CAP_COMPANY_WIKI", raising=False)

        # 2) Everflow with ALPHAENGINE disabled: transcript is skipped in BOTH catalog discovery & YAML fallback
        _clean_cap_env(monkeypatch, app_env="dalton")
        monkeypatch.setenv("DALTON_CAP_ALPHAENGINE", "false")
        monkeypatch.setenv("DALTON_CAP_DATA_JOBS", "false")
        monkeypatch.setenv("DALTON_CAP_CONVERSATION_ARCHIVE", "false")

        probed_routes_catalog: list[str] = []

        async def _catalog_bridge_caller(
            tool_name: str,
            arguments: dict[str, Any],
            *,
            timeout_s: float = 45.0,
        ) -> dict[str, Any]:
            if tool_name == "catalog":
                return {
                    "routes": [
                        {"id": "alphaengine", "category": "research"},
                        {"id": "transcript", "category": "research"},
                        {"id": "sec", "category": "finance"},
                    ]
                }
            probed_routes_catalog.append(str(arguments.get("route") or ""))
            return {"ok": True, "date": "2026-11-20"}

        web_ok = create_autospec(health_mod.default_web_search_probe, return_value={"latest_date": "2026-11-20"})
        x_ok = create_autospec(health_mod.default_x_search_probe, return_value={"latest_date": "2026-11-20"})
        conv_ok = create_autospec(health_mod.default_conversation_probe, return_value={"latest_date": "2026-11-20"})

        await health_mod.run_all_health_checks(
            bridge_caller=create_autospec(health_mod.default_bridge_rpc_call, side_effect=_catalog_bridge_caller),
            web_search_prober=web_ok,
            x_search_prober=x_ok,
            market_quote_prober=market_spy,
            sec_filings_prober=sec_spy,
            conversation_prober=conv_ok,
            persist=False,
        )
        assert "alphaengine" not in probed_routes_catalog
        assert "transcript" not in probed_routes_catalog
        assert "sec" in probed_routes_catalog

        # YAML fallback path (catalog() fails)
        probed_routes_yaml: list[str] = []

        async def _fallback_bridge_caller(
            tool_name: str,
            arguments: dict[str, Any],
            *,
            timeout_s: float = 45.0,
        ) -> dict[str, Any]:
            if tool_name == "catalog":
                raise RuntimeError("catalog unavailable")
            probed_routes_yaml.append(str(arguments.get("route") or ""))
            return {"ok": True, "date": "2026-11-20"}

        await health_mod.run_all_health_checks(
            bridge_caller=create_autospec(health_mod.default_bridge_rpc_call, side_effect=_fallback_bridge_caller),
            web_search_prober=web_ok,
            x_search_prober=x_ok,
            market_quote_prober=market_spy,
            sec_filings_prober=sec_spy,
            conversation_prober=conv_ok,
            persist=False,
        )
        assert "alphaengine" not in probed_routes_yaml
        assert "transcript" not in probed_routes_yaml
        assert "sec" in probed_routes_yaml

    @pytest.mark.asyncio
    async def test_system_jobs_hides_ops_jobs_and_skips_bridge_when_disabled(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _clean_cap_env(monkeypatch, app_env="core")
        _install_no_outbound_http_guard(monkeypatch)

        ops = await system_jobs_mod._fetch_ops_jobs()
        assert ops == []

        status_code, payload = await system_jobs_mod._call_host_bridge("GET", "/jobs/ops")
        assert status_code == 503
        assert payload is not None and payload.get("error") == "capability_disabled"

    @pytest.mark.asyncio
    async def test_notify_transport_and_dispatch_never_connect_when_channel_disabled(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _clean_cap_env(monkeypatch, app_env="core")
        http_guard = _install_no_outbound_http_guard(monkeypatch)

        res_bridge = await dispatch_mod.post_bridge_notify(["feishu:user:ou_1"], "hello")
        assert res_bridge["ok"] is False
        assert res_bridge["error_code"] == "capability_disabled"

        res_dt = await transport_mod.dispatch_data_task_target_via_gateway(
            run_id="run-1",
            target="feishu:user:ou_1",
            gateway_url="http://127.0.0.1:8962",
            service_token="tok",
        )
        assert res_dt["ok"] is False
        assert res_dt["error_code"] == "capability_disabled"

        res_auto = await transport_mod.post_automation_gateway_notify(
            "00000000-0000-0000-0000-000000000001",
            target="discord:user:12345",
            gateway_url="http://127.0.0.1:8962",
            service_token="tok",
        )
        assert res_auto["ok"] is False
        assert res_auto["error_code"] == "capability_disabled"

        retried = await dispatch_mod.retry_failed_notify_deliveries()
        assert retried == 0

        assert http_guard.call_count == 0

    @pytest.mark.asyncio
    async def test_data_task_first_dispatch_skips_disabled_channel_before_claim(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Round 3 Item 1 (codex med 2): data task initial delivery checks channel capability BEFORE claiming."""
        _clean_cap_env(monkeypatch, app_env="dalton")
        monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "false")
        http_guard = _install_no_outbound_http_guard(monkeypatch)

        fake_cur = create_autospec(psycopg.AsyncCursor, instance=True)
        fake_cur.rowcount = 1
        fake_conn = create_autospec(psycopg.AsyncConnection, instance=True)

        @asynccontextmanager
        async def _tx_ctx():
            yield

        @asynccontextmanager
        async def _cur_ctx(*args: Any, **kwargs: Any):
            yield fake_cur

        fake_conn.transaction.side_effect = _tx_ctx
        fake_conn.cursor.side_effect = _cur_ctx

        monkeypatch.setattr(
            data_jobs_scheduler_mod,
            "check_scheduler_lock",
            create_autospec(data_jobs_scheduler_mod.check_scheduler_lock, return_value=None),
        )

        claimed: list[tuple[str, str]] = []
        sent_targets: list[str] = []

        async def _fake_claim(
            execution_id: str,
            channel: str,
            target: str,
            **kwargs: Any,
        ) -> bool:
            claimed.append((channel, target))
            return True

        async def _fake_post(
            targets: list[str],
            *,
            run_id: str,
            gateway_url: str | None = None,
            **kwargs: Any,
        ) -> dict[str, Any]:
            sent_targets.extend(targets)
            return {
                "ok": True,
                "results": [{"target": t, "ok": True, "status": "sent"} for t in targets],
            }

        async def _fake_mark(*args: Any, **kwargs: Any) -> bool:
            return True

        # Case 1: only Feishu target -> skipped with 0 claims
        status_feishu_only = await data_jobs_scheduler_mod.dispatch_data_task_run_notification(
            fake_conn,
            lock_conn=fake_conn,
            run_id="00000000-0000-0000-0000-000000000101",
            job_key="us_macro_fred",
            db_outbox_payload={"text": "Macro summary"},
            evaluate_eligibility_fn=create_autospec(
                dispatch_mod.evaluate_user_notify_eligibility,
                return_value=(True, None, ["feishu:user:ou_1"]),
            ),
            claim_target_fn=create_autospec(dispatch_mod.claim_target_delivery, side_effect=_fake_claim),
            post_notify_fn=create_autospec(transport_mod.post_data_task_gateway_notify, side_effect=_fake_post),
            mark_target_fn=create_autospec(dispatch_mod.mark_target_delivery, side_effect=_fake_mark),
            fetch_deliveries_fn=create_autospec(dispatch_mod.fetch_execution_deliveries, return_value=[]),
        )
        assert status_feishu_only == "skipped"
        assert claimed == []
        assert sent_targets == []

        # Case 2: Feishu + Discord -> only Discord is claimed & dispatched
        status_mixed = await data_jobs_scheduler_mod.dispatch_data_task_run_notification(
            fake_conn,
            lock_conn=fake_conn,
            run_id="00000000-0000-0000-0000-000000000102",
            job_key="us_macro_fred",
            db_outbox_payload={"text": "Macro summary"},
            evaluate_eligibility_fn=create_autospec(
                dispatch_mod.evaluate_user_notify_eligibility,
                return_value=(True, None, ["feishu:user:ou_1", "discord:user:999"]),
            ),
            claim_target_fn=create_autospec(dispatch_mod.claim_target_delivery, side_effect=_fake_claim),
            post_notify_fn=create_autospec(transport_mod.post_data_task_gateway_notify, side_effect=_fake_post),
            mark_target_fn=create_autospec(dispatch_mod.mark_target_delivery, side_effect=_fake_mark),
            fetch_deliveries_fn=create_autospec(
                dispatch_mod.fetch_execution_deliveries,
                side_effect=[
                    [],
                    [{"channel": "discord", "target": "discord:user:999", "status": "sent"}],
                ],
            ),
        )
        assert status_mixed == "dispatched"
        assert claimed == [("discord", "discord:user:999")]
        assert sent_targets == ["discord:user:999"]
        assert http_guard.call_count == 0

    @pytest.mark.asyncio
    async def test_core_explicit_conversation_archive_capability_allows_actual_search(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Round 3 Item 2 (codex med 5): DALTON_CAP_CONVERSATION_ARCHIVE=true in Core executes real search."""
        monkeypatch.setattr(
            conversation_tools_mod,
            "get_user_tier",
            create_autospec(access_tiers_mod.get_user_tier, return_value="internal"),
        )
        monkeypatch.setattr(
            sharing_mod,
            "get_workspace_settings",
            create_autospec(
                sharing_mod.get_workspace_settings,
                return_value={"workspace_id": "ws-1", "team_memory_enabled": True},
            ),
        )
        search_mock = create_autospec(
            conversation_tools_mod.hybrid_search_conversations,
            return_value={"ok": True, "count": 1, "cards": [{"id": "card-1", "quote": "NVDA view"}]},
        )
        monkeypatch.setattr(
            conversation_tools_mod,
            "hybrid_search_conversations",
            search_mock,
        )

        # Core + explicit DALTON_CAP_CONVERSATION_ARCHIVE=true (dalton.core.yaml has conversations.enabled=false)
        _clean_cap_env(monkeypatch, app_env="core")
        monkeypatch.setenv("DALTON_CAP_CONVERSATION_ARCHIVE", "true")
        assert get_dalton_config().conversations.enabled is False

        tools = build_dalton_tools("analyst", user_tier="internal")
        conv_tool = next(t for t in tools if t.name == "conversation_search")
        raw_on = await conv_tool.ainvoke(
            {"query": "NVDA"},
            config={"configurable": {"user_id": "u-internal", "workspace_id": "ws-1", "role": "analyst"}},
        )
        payload_on = json.loads(raw_on)
        assert payload_on["ok"] is True
        assert payload_on["count"] == 1
        assert search_mock.call_count == 1

        # Core without override: blocked without calling hybrid_search_conversations
        _clean_cap_env(monkeypatch, app_env="core")
        search_mock.reset_mock()
        raw_off = await conv_tool.ainvoke(
            {"query": "NVDA"},
            config={"configurable": {"user_id": "u-internal", "workspace_id": "ws-1", "role": "analyst"}},
        )
        payload_off = json.loads(raw_off)
        assert payload_off["ok"] is False
        assert payload_off["error"] == "team_memory_disabled"
        assert search_mock.call_count == 0

    @pytest.mark.asyncio
    async def test_retry_failed_notify_deliveries_excludes_disabled_channels_in_sql_query(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Round 3 Item 4 (codex new 1): disabled channels are filtered out in SQL before LIMIT 5."""
        executed_queries: list[tuple[str, tuple[Any, ...]]] = []

        fake_cur = create_autospec(psycopg.AsyncCursor, instance=True)

        async def _fake_execute(sql: Any, params: Any = None) -> None:
            executed_queries.append((str(sql), tuple(params or ())))

        fake_cur.execute.side_effect = _fake_execute
        fake_cur.fetchall.return_value = []

        fake_conn = create_autospec(psycopg.AsyncConnection, instance=True)

        @asynccontextmanager
        async def _cur_ctx(*args: Any, **kwargs: Any):
            yield fake_cur

        @asynccontextmanager
        async def _conn_ctx(*args: Any, **kwargs: Any):
            yield fake_conn

        fake_conn.cursor.side_effect = _cur_ctx
        monkeypatch.setattr(
            dispatch_mod,
            "get_db_connection",
            create_autospec(dispatch_mod.get_db_connection, side_effect=_conn_ctx),
        )

        dummy_post = create_autospec(dispatch_mod.post_bridge_notify, return_value={"ok": True, "results": []})

        # 1) Everflow (all channels enabled): no channel exclusion clause added (exact original SQL)
        _clean_cap_env(monkeypatch, app_env="dalton")
        assert disabled_channel_names() == []
        executed_queries.clear()
        await dispatch_mod.retry_failed_notify_deliveries(post_notify_fn=dummy_post, limit=5)
        assert len(executed_queries) >= 1
        ef_sql, ef_params = executed_queries[0]
        assert "LOWER(COALESCE(d.channel, '')) <> ALL" not in ef_sql
        assert ef_params[-1] == 5

        # 2) Feishu disabled: SQL excludes feishu BEFORE ORDER BY ... LIMIT 5
        monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "false")
        assert disabled_channel_names() == ["feishu"]
        executed_queries.clear()
        await dispatch_mod.retry_failed_notify_deliveries(post_notify_fn=dummy_post, limit=5)
        assert len(executed_queries) >= 1
        filtered_sql, filtered_params = executed_queries[0]
        excl_idx = filtered_sql.index("LOWER(COALESCE(d.channel, '')) <> ALL(%s)")
        order_idx = filtered_sql.index("ORDER BY d.updated_at ASC")
        assert excl_idx < order_idx
        assert filtered_params[-2] == ["feishu"]
        assert filtered_params[-1] == 5

    @pytest.mark.asyncio
    async def test_weixin_qr_proxy_returns_404_when_channel_disabled_and_uses_gateway_url(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Round 3 Item 6 (grok rem 1): _proxy_to_gateway_weixin returns 404 when channel/gateway disabled."""
        orig_async_client = httpx.AsyncClient
        orig_async_request = httpx.AsyncClient.request
        http_guard = _install_no_outbound_http_guard(monkeypatch)

        _clean_cap_env(monkeypatch, app_env="dalton")
        monkeypatch.setenv("DALTON_CAP_CHANNEL_WEIXIN", "false")
        with pytest.raises(HTTPException) as exc_wx:
            await channels_router_mod._proxy_to_gateway_weixin(
                "POST", "/internal/weixin/qrcode/start", user_id="u-1"
            )
        assert exc_wx.value.status_code == 404

        _clean_cap_env(monkeypatch, app_env="dalton")
        monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "false")
        with pytest.raises(HTTPException) as exc_gw:
            await channels_router_mod._proxy_to_gateway_weixin(
                "POST", "/internal/weixin/qrcode/start", user_id="u-1"
            )
        assert exc_gw.value.status_code == 404
        assert http_guard.call_count == 0

        # Enabled: proxies to get_dalton_channel_gateway_url()
        monkeypatch.setattr(httpx, "AsyncClient", orig_async_client)
        _clean_cap_env(monkeypatch, app_env="dalton")
        monkeypatch.setenv("CHANNEL_GATEWAY_URL", "http://gw.internal:8962")
        seen_urls: list[str] = []

        async def _fake_request(self: Any, method: str, url: str, **kwargs: Any) -> httpx.Response:
            seen_urls.append(url)
            return httpx.Response(200, json={"session_key": "sk-1", "status": "wait"})

        monkeypatch.setattr(
            httpx.AsyncClient,
            "request",
            create_autospec(orig_async_request, side_effect=_fake_request),
        )
        res = await channels_router_mod._proxy_to_gateway_weixin(
            "POST", "/internal/weixin/qrcode/start", user_id="u-1"
        )
        assert res["session_key"] == "sk-1"
        assert seen_urls == [f"{get_dalton_channel_gateway_url()}/internal/weixin/qrcode/start"]

    @pytest.mark.asyncio
    async def test_channel_weixin_disabled_blocks_weixin_routes_omits_bindings_and_preserves_other_settings(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """§3.1 (2) & §7.1: with channel_weixin=off, /weixin/* 404s, /bindings & I-4 omit weixin, /settings preserves DB weixin key."""
        _clean_cap_env(monkeypatch, app_env="dalton")
        monkeypatch.setenv("DALTON_CAP_CHANNEL_WEIXIN", "false")
        monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "s" * 40)
        client = TestClient(_make_dalton_test_app())
        svc_hdr = {"X-Service-Token": "s" * 40, "X-Gateway-Epoch": "1"}

        # 1) All dedicated /weixin/* web & internal routes return 404
        for method, path, body in (
            ("GET", "/api/v1/dalton/channels/weixin/admin/overview", None),
            ("PUT", "/api/v1/dalton/channels/weixin/admin/config", {"enabled": True}),
            ("DELETE", "/api/v1/dalton/channels/weixin/admin/accounts/00000000-0000-0000-0000-000000000001", None),
            ("DELETE", "/api/v1/dalton/channels/weixin/admin/users/u-1/weixin", None),
            ("POST", "/api/v1/dalton/channels/weixin/qrcode/start", None),
            ("POST", "/api/v1/dalton/channels/internal/weixin/accounts/reconcile", {}),
            ("GET", "/api/v1/dalton/channels/internal/weixin/accounts/00000000-0000-0000-0000-000000000001", None),
        ):
            r = client.request(method, path, headers=svc_hdr, json=body)
            assert r.status_code == 404, f"{method} {path} returned {r.status_code}"

        # 2) Shared platform routes reject platform=weixin with 404 (including unbind & I-1/I-3)
        assert client.post("/api/v1/dalton/channels/bind-codes", json={"platform": "weixin"}).status_code == 404
        assert client.delete("/api/v1/dalton/channels/bindings/weixin").status_code == 404
        assert (
            client.post(
                "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
                headers=svc_hdr,
                json={
                    "platform": "weixin",
                    "platform_user_id": "wx1",
                    "chat_address": "weixin:@me",
                    "thread_scope_key": "dm:wx1",
                    "message_id": "m1",
                },
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/dalton/channels/internal/bind-code/consume",
                headers=svc_hdr,
                json={"action": "unbind", "platform": "weixin", "user_id": "u-1"},
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/dalton/channels/internal/session/command",
                headers=svc_hdr,
                json={
                    "cmd": "help",
                    "platform": "weixin",
                    "platform_user_id": "wx1",
                    "scope_key": "dm:wx1",
                    "message_id": "m2",
                },
            ).status_code
            == 404
        )

        # 3) GET /bindings omits weixin keys completely when channel_weixin=off
        monkeypatch.setattr(
            channels_router_mod,
            "get_channel_internal_state",
            create_autospec(
                channels_router_mod.get_channel_internal_state,
                return_value={
                    "user_id": "u-1",
                    "user_tier": "internal",
                    "home_workspace_id": "00000000-0000-0000-0000-000000000009",
                    "identities": {
                        "feishu": {"platform_user_id": "ou_1", "platform_username": "A"},
                    },
                    "settings": {"version": "1", "apps": {"feishu": {"preferred": "feishu:@me"}}},
                    "chat_bindings": [],
                },
            ),
        )
        r_bindings = client.get("/api/v1/dalton/channels/bindings")
        assert r_bindings.status_code == 200
        body = r_bindings.json()
        assert "weixin" not in body["bindings"]
        assert "weixin" not in body["identities"]
        assert "weixin_account" not in body
        assert "feishu" in body["bindings"]

    @pytest.mark.asyncio
    async def test_post_bridge_notify_checks_per_target_without_dual_master_gate(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Round 3 Item 7 (grok rem 2): post_bridge_notify filters targets per channel instead of requiring both master switches upfront."""
        # 1) Bridge ON + Feishu OFF + Discord ON -> sends ONLY Discord target
        _clean_cap_env(monkeypatch, app_env="dalton")
        monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "false")
        posted_bodies: list[dict[str, Any]] = []

        async def _fake_post(self: Any, url: str, *, json: Any = None, **kwargs: Any) -> httpx.Response:
            posted_bodies.append(dict(json or {}))
            return httpx.Response(
                200,
                json={"ok": True, "results": [{"target": t, "ok": True} for t in (json or {}).get("targets", [])]},
            )

        monkeypatch.setattr(
            httpx.AsyncClient,
            "post",
            create_autospec(httpx.AsyncClient.post, side_effect=_fake_post),
        )
        res_partial = await dispatch_mod.post_bridge_notify(
            ["feishu:user:ou_1", "discord:user:999"],
            "hello",
        )
        assert res_partial["ok"] is True
        assert len(posted_bodies) == 1
        assert posted_bodies[0]["targets"] == ["discord:user:999"]

        # 2) Bridge ON + Channel gateway OFF -> per-target results report capability_disabled, 0 HTTP calls
        _clean_cap_env(monkeypatch, app_env="dalton")
        monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "false")
        http_guard = _install_no_outbound_http_guard(monkeypatch)
        res_gw_off = await dispatch_mod.post_bridge_notify(["feishu:user:ou_1"], "hello")
        assert res_gw_off["ok"] is False
        assert res_gw_off["error_code"] == "capability_disabled"
        assert res_gw_off["results"] == [
            {"target": "feishu:user:ou_1", "ok": False, "error": "capability_disabled"}
        ]
        assert http_guard.call_count == 0

        # 3) Bridge OFF + Channel gateway ON -> capability_disabled, 0 HTTP calls
        _clean_cap_env(monkeypatch, app_env="dalton")
        monkeypatch.setenv("DALTON_CAP_RESEARCHDATA_BRIDGE", "false")
        res_br_off = await dispatch_mod.post_bridge_notify(["discord:user:999"], "hello")
        assert res_br_off["ok"] is False
        assert res_br_off["error_code"] == "capability_disabled"
        assert http_guard.call_count == 0


# ---------------------------------------------------------------------------
# 10. Anti-leakage gate #4 (Batch 2b): Bundled plugins & MCP servers registry
# ---------------------------------------------------------------------------


class TestBundledPluginsAndMcpRegistrationGate:
    def test_every_shipped_bundle_and_mcp_server_is_registered_with_capability(self) -> None:
        plugins_dir = REPO_ROOT / "plugins"
        disk_bundle_names: set[str] = set()
        disk_server_names: set[str] = set()

        for bundle_dir in sorted(p for p in plugins_dir.iterdir() if p.is_dir() and not p.name.startswith((".", "_"))):
            manifest = json.loads((bundle_dir / "plugin.json").read_text(encoding="utf-8"))
            bname = manifest.get("name")
            assert isinstance(bname, str) and bname, f"{bundle_dir.name}/plugin.json missing name"
            disk_bundle_names.add(bname)

            mcp_path = bundle_dir / "mcp.json"
            if mcp_path.is_file():
                mcp_doc = json.loads(mcp_path.read_text(encoding="utf-8"))
                disk_server_names.update((mcp_doc.get("mcpServers") or {}).keys())

        unregistered_bundles = sorted(disk_bundle_names - set(BUNDLED_PLUGIN_CAPABILITY_MAP.keys()))
        assert not unregistered_bundles, (
            "Unregistered bundled plugin(s) — add each to "
            "src/dalton/capabilities.py::BUNDLED_PLUGIN_CAPABILITY_MAP: "
            + ", ".join(unregistered_bundles)
        )
        from src.dalton.capabilities import EXTRA_ONLY_BUNDLED_PLUGINS

        assert EXTRA_ONLY_BUNDLED_PLUGINS.isdisjoint(disk_bundle_names), (
            "Private commercial extra plugins must never live under public plugins/: "
            + ", ".join(sorted(EXTRA_ONLY_BUNDLED_PLUGINS & disk_bundle_names))
        )
        stale_bundles = sorted(
            set(BUNDLED_PLUGIN_CAPABILITY_MAP.keys()) - disk_bundle_names - set(EXTRA_ONLY_BUNDLED_PLUGINS)
        )
        assert not stale_bundles, f"Stale entry(ies) in BUNDLED_PLUGIN_CAPABILITY_MAP: {stale_bundles}"

        unregistered_servers = sorted(disk_server_names - set(MCP_SERVER_CAPABILITY_MAP.keys()))
        assert not unregistered_servers, (
            "Unregistered bundled MCP server(s) — add each to "
            "src/dalton/capabilities.py::MCP_SERVER_CAPABILITY_MAP: "
            + ", ".join(unregistered_servers)
        )

        # Independent proprietary check: dalton-data & researchdata may never be marked CORE_CAPABILITY
        assert BUNDLED_PLUGIN_CAPABILITY_MAP["dalton-data"] is CapabilityId.RESEARCHDATA_BRIDGE
        assert BUNDLED_PLUGIN_CAPABILITY_MAP["dalton-sec"] is CORE_CAPABILITY
        assert MCP_SERVER_CAPABILITY_MAP["researchdata"] is CapabilityId.RESEARCHDATA_BRIDGE
        assert MCP_SERVER_CAPABILITY_MAP["dalton_sec"] is CORE_CAPABILITY

    @pytest.mark.parametrize(
        ("app_env", "dalton_profile"),
        [("core", None), ("", "core")],
    )
    def test_core_profile_hides_dalton_data_and_researchdata_across_config_and_plugins(
        self,
        monkeypatch: pytest.MonkeyPatch,
        app_env: str,
        dalton_profile: str | None,
    ) -> None:
        from ptc_agent.config.plugins import bundled_mcp_servers, bundles
        from src.server.services.plugins.bundled import bundled_names, component_owners

        _clean_cap_env(monkeypatch, app_env=app_env, dalton_profile=dalton_profile)

        bundle_dir_names = {b.name for b in bundles()}
        assert "dalton_data" not in bundle_dir_names
        assert "dalton_sec" in bundle_dir_names

        api_names = bundled_names()
        assert "dalton-data" not in api_names
        assert "dalton-sec" in api_names

        server_names = {s.name for s in bundled_mcp_servers()}
        assert "researchdata" not in server_names
        assert "dalton_sec" in server_names

        owners = component_owners()
        assert "researchdata" not in owners.servers
        assert owners.servers.get("dalton_sec") == "dalton-sec"


@pytest.fixture(autouse=True)
def _drop_profile_config_caches_after_test():
    """These tests switch APP_ENV / DALTON_PROFILE and reload config; monkeypatch
    restores the env afterwards but not the config caches, so a later test in the
    same worker would read the Dalton or core overlay. Clear them on the way out."""
    yield
    from src.config.core import clear_config_cache as _clear_config_cache
    from src.dalton.settings import get_dalton_config as _get_dalton_config

    _clear_config_cache()
    _get_dalton_config.cache_clear()
# 6. Anti-leakage gate #4 (Batch 3 Part 1): skills, sources.yaml, prompts & README
# ---------------------------------------------------------------------------


_B3_PROPRIETARY_BLACKLIST: tuple[str, ...] = (
    "researchdata",
    "alphaengine",
    "guidepoint",
    "sales-notes",
    "tmtb",
    "funda-ai",
    "feishu",
    "weixin",
    "seed-asr",
    "dalton-13f-tracker",
    "everflow",
)


class TestBatch3BackendTextAndSkillGates:
    def test_all_dalton_skills_and_sources_yaml_explicitly_classified(self) -> None:
        from ptc_agent.agent.middleware.skills import dalton_registry as dr_mod
        from src.dalton.data_map import builder as dm_builder

        disk_skills = {
            p.name
            for p in dr_mod.DALTON_SKILLS_DIR.iterdir()
            if p.is_dir() and not p.name.startswith(".")
        }
        assert set(dr_mod.DALTON_SKILL_CAPABILITY_MAP.keys()) == disk_skills

        spec = dm_builder.load_sources_spec()
        for sec in ("catalog_routes", "direct_tools"):
            for k, entry in (spec.get(sec) or {}).items():
                assert "capability" in entry, f"sources.yaml {sec}.{k} missing capability"
        for item in spec.get("unavailable_sources") or []:
            assert "capability" in item, f"sources.yaml unavailable_sources.{item.get('id')} missing capability"

    def test_core_profile_blocks_disabled_skills_and_emits_zero_proprietary_prompt_text(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ptc_agent.agent.backends.automations import render_automations_readme
        from ptc_agent.agent.middleware.skills import dalton_registry as dr_mod
        from ptc_agent.agent.middleware.skills import registry as skill_reg_mod
        from ptc_agent.agent.prompts.loader import PromptLoader, reset_loader
        from src.dalton.data_map import builder as dm_builder

        _clean_cap_env(monkeypatch, app_env="core")
        dm_builder.set_turn_data_map(None)
        reset_loader()

        # Disabled skills refused on get_skill() and excluded from sandbox sync
        disabled = dr_mod.disabled_dalton_skills()
        assert len(disabled) == 22
        outside = skill_reg_mod.skills_outside_sandbox()
        for name in disabled:
            assert skill_reg_mod.get_skill(name) is None
            assert name in outside

        # Core prompts, <data_map>, and AutomationsBackend README contain 0 blacklisted terms
        loader = PromptLoader()
        surfaces = {
            "system_analyst": loader.get_system_prompt(role="analyst", channels_enabled=True),
            "system_cos": loader.get_system_prompt(role="chief_of_staff", channels_enabled=True),
            "static_data_map": dm_builder.render_static_data_map_markdown(team_memory_enabled=True),
            "automations_readme": render_automations_readme(),
        }
        for label, text in surfaces.items():
            lowered = text.lower()
            hits = [term for term in _B3_PROPRIETARY_BLACKLIST if term in lowered]
            assert not hits, f"Core {label} leaked proprietary terms: {hits}"

    def test_core_assembled_skills_and_workflows_have_zero_proprietary_terms_and_compile(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ptc_agent.agent.middleware.background_subagent.workflow.engine import compile_check
        from ptc_agent.agent.middleware.skills import dalton_registry as dr_mod
        from src.dalton.capabilities import effective_capabilities
        from src.dalton.content_assembly import read_assembled_text

        _clean_cap_env(monkeypatch, app_env="core")
        core_caps = effective_capabilities()

        # All 39 Core-visible Dalton skills assemble cleanly with 0 proprietary hits
        core_skills = sorted(
            name for name in dr_mod.DALTON_SKILL_DEFINITIONS
            if dr_mod.is_dalton_skill_enabled(name)
        )
        assert len(core_skills) == 39
        assert "dalton-13f-tracker" not in core_skills
        assert "dalton-bullbear-tracker" not in core_skills

        for sk in core_skills:
            sk_dir = dr_mod.DALTON_SKILLS_DIR / sk
            for fp in sorted(sk_dir.rglob("*")):
                if not fp.is_file() or fp.suffix.lower() not in (".md", ".txt", ".json", ".yaml", ".yml"):
                    continue
                assembled = read_assembled_text(fp, capabilities=core_caps)
                assert "DALTON_CAP" not in assembled, f"Unresolved marker in {fp}"
                lowered = assembled.lower()
                hits = [term for term in _B3_PROPRIETARY_BLACKLIST if term in lowered]
                assert not hits, f"Core skill {fp.relative_to(REPO_ROOT)} leaked {hits}"

        # All 6 workflows assemble cleanly, pass compile_check, and contain 0 proprietary hits
        wf_root = REPO_ROOT / "workflows"
        for wf_dir in sorted(p for p in wf_root.iterdir() if p.is_dir()):
            for fp in sorted(wf_dir.rglob("*")):
                if not fp.is_file() or fp.suffix.lower() not in (".js", ".json", ".md"):
                    continue
                assembled = read_assembled_text(fp, capabilities=core_caps)
                assert "DALTON_CAP" not in assembled, f"Unresolved marker in {fp}"
                lowered = assembled.lower()
                hits = [term for term in _B3_PROPRIETARY_BLACKLIST if term in lowered]
                assert not hits, f"Core workflow {fp.relative_to(REPO_ROOT)} leaked {hits}"
                if fp.suffix.lower() == ".js" and wf_dir.name != "_shared":
                    compile_check(assembled)
                elif fp.suffix.lower() == ".json":
                    json.loads(assembled)

    def test_zero_everflowinv_domain_in_code_scripts_and_core_surfaces(self) -> None:
        from ptc_agent.agent.middleware.skills import dalton_registry as dr_mod
        from src.dalton.content_assembly import read_assembled_text

        domain_re = re.compile(r"everflowinv\.com", re.IGNORECASE)
        for root in (
            REPO_ROOT / "src",
            REPO_ROOT / "web" / "src",
            REPO_ROOT / "docs-site" / "src",
        ):
            for fp in sorted(root.rglob("*")):
                if not fp.is_file() or fp.suffix.lower() not in (
                    ".py", ".ts", ".tsx", ".js", ".mjs", ".md", ".mdx", ".json", ".yaml", ".yml", ".j2", ".astro",
                ):
                    continue
                text = fp.read_text(encoding="utf-8", errors="ignore")
                assert not domain_re.search(text), (
                    f"Forbidden internal domain 'everflowinv.com' found in {fp.relative_to(REPO_ROOT)}"
                )

        # Skill scripts must never hardcode everflowinv.com
        for fp in sorted(dr_mod.DALTON_SKILLS_DIR.rglob("*.py")):
            text = fp.read_text(encoding="utf-8", errors="ignore")
            assert not domain_re.search(text), (
                f"Forbidden internal domain 'everflowinv.com' in script {fp.relative_to(REPO_ROOT)}"
            )

        # Core-assembled skill markdown must never contain everflowinv.com
        for fp in sorted(dr_mod.DALTON_SKILLS_DIR.rglob("*.md")):
            assembled = read_assembled_text(fp, capabilities=frozenset())
            assert not domain_re.search(assembled), (
                f"Forbidden internal domain 'everflowinv.com' in Core skill {fp.relative_to(REPO_ROOT)}"
            )


class TestDeploymentCredentialsReadContract:
    """Verify §2.3 read contract, single-source precedence, and redirect URI gating."""

    @pytest.fixture(autouse=True)
    def _reset_state(self, monkeypatch: pytest.MonkeyPatch):
        from src.dalton.deployment_credentials.snapshot import reset_active_snapshot_for_test
        from src.server.services.setup_settings import environment as setup_env
        from src.server.services.setup_settings.catalog import key_specs

        for key in (
            "DALTON_GOOGLE_OAUTH_CLIENT_ID",
            "DALTON_GOOGLE_OAUTH_CLIENT_SECRET",
            "DALTON_FEISHU_APP_ID",
            "DALTON_FEISHU_APP_SECRET",
            "DALTON_FEISHU_ENCRYPT_KEY",
            "DALTON_FEISHU_VERIFICATION_TOKEN",
            "PUBLIC_APP_URL",
            "DALTON_FRONTEND_URL",
            "FRONTEND_URL",
        ):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("DALTON_ENABLED", "1")
        monkeypatch.setattr(setup_env, "_at_start", None)
        key_specs.cache_clear()
        reset_active_snapshot_for_test()
        yield
        reset_active_snapshot_for_test()
        key_specs.cache_clear()

    def test_google_oauth_env_pair_half_pair_and_redirect_uri_gate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.dalton.deployment_credentials import (
            CredentialGroupResult,
            get_credential_group,
            google_oauth_ready,
        )
        from src.dalton.deployment_credentials.snapshot import build_snapshot, set_active_snapshot
        from src.server.services.setup_settings import environment as setup_env

        # Full env pair wins over saved rows
        monkeypatch.setenv("DALTON_GOOGLE_OAUTH_CLIENT_ID", "env-cid")
        monkeypatch.setenv("DALTON_GOOGLE_OAUTH_CLIENT_SECRET", "test-secret-not-real-env-01")
        monkeypatch.setattr(setup_env, "_at_start", None)
        set_active_snapshot(
            build_snapshot(
                4,
                {
                    "DALTON_GOOGLE_OAUTH_CLIENT_ID": "saved-cid",
                    "DALTON_GOOGLE_OAUTH_CLIENT_SECRET": "test-secret-not-real-saved-02",
                },
            )
        )
        res = get_credential_group("google_oauth")
        assert isinstance(res, CredentialGroupResult)
        assert res.group == "google_oauth"
        assert res.source == "env"
        assert res.revision == 4
        assert res.ready is True
        assert dict(res.values) == {
            "DALTON_GOOGLE_OAUTH_CLIENT_ID": "env-cid",
            "DALTON_GOOGLE_OAUTH_CLIENT_SECRET": "test-secret-not-real-env-01",
        }

        # Redirect URI eligibility gates google_oauth_ready()
        monkeypatch.setenv("PUBLIC_APP_URL", "https://192.168.1.10")
        assert google_oauth_ready() is False
        monkeypatch.setenv("PUBLIC_APP_URL", "https://dalton.internal")
        assert google_oauth_ready() is False
        monkeypatch.setenv("PUBLIC_APP_URL", "http://research.example.com")
        assert google_oauth_ready() is False
        monkeypatch.setenv("PUBLIC_APP_URL", "https://research.example.com")
        assert google_oauth_ready() is True
        monkeypatch.setenv("PUBLIC_APP_URL", "http://localhost:8088")
        assert google_oauth_ready() is True

        # Single-sided env locks to env with ready=False and empty values (never falls back to saved)
        monkeypatch.delenv("DALTON_GOOGLE_OAUTH_CLIENT_SECRET", raising=False)
        monkeypatch.setattr(setup_env, "_at_start", None)
        half = get_credential_group("google_oauth")
        assert half.source == "env"
        assert half.ready is False
        assert dict(half.values) == {}
        assert google_oauth_ready() is False

    @pytest.mark.asyncio
    async def test_feishu_app_precedence_half_saved_locks_and_vault_fallback_or_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.dalton.deployment_credentials import (
            feishu_app_ready,
            get_credential_group,
            get_feishu_event_credentials,
            resolve_credential_group,
        )
        from src.dalton.deployment_credentials import snapshot as snap_mod
        from src.dalton.deployment_credentials.snapshot import build_snapshot, set_active_snapshot

        # Single-sided saved + full Vault pair -> locks to saved, ready=False, never falls back to Vault
        set_active_snapshot(
            build_snapshot(
                2,
                {"DALTON_FEISHU_APP_ID": "saved-app-only"},
                feishu_vault_pair={
                    "DALTON_FEISHU_APP_ID": "vault-app-id",
                    "DALTON_FEISHU_APP_SECRET": "test-secret-not-real-vault-03",
                },
            )
        )
        locked = get_credential_group("feishu_app")
        assert locked.source == "saved"
        assert locked.ready is False
        assert dict(locked.values) == {}
        assert feishu_app_ready() is False

        resolved_locked = await resolve_credential_group("feishu_app")
        assert resolved_locked.source == "saved"
        assert resolved_locked.ready is False

        # Neither env nor saved -> Vault fallback (sync reads slot, async resolves live & updates slot)
        set_active_snapshot(
            build_snapshot(
                3,
                {"DALTON_FEISHU_VERIFICATION_TOKEN": "test-secret-not-real-evt-04"},
                feishu_vault_pair={
                    "DALTON_FEISHU_APP_ID": "vault-old-id",
                    "DALTON_FEISHU_APP_SECRET": "test-secret-not-real-old-05",
                },
            )
        )
        sync_v = get_credential_group("feishu_app")
        assert sync_v.source == "vault_readonly"
        assert sync_v.ready is True
        assert sync_v.values["DALTON_FEISHU_APP_ID"] == "vault-old-id"
        assert feishu_app_ready() is True

        # feishu_event is independent and ready with single key
        evt = get_feishu_event_credentials()
        assert evt.group == "feishu_event"
        assert evt.source == "saved"
        assert evt.ready is True
        assert dict(evt.values) == {
            "DALTON_FEISHU_VERIFICATION_TOKEN": "test-secret-not-real-evt-04",
        }

        # Async resolve_credential_group("feishu_app") queries Vault live and updates active snapshot
        orig_query_vault = snap_mod.query_feishu_vault_pair_strict
        monkeypatch.setattr(
            snap_mod,
            "query_feishu_vault_pair_strict",
            create_autospec(
                orig_query_vault,
                return_value=(
                    {
                        "DALTON_FEISHU_APP_ID": "vault-new-id",
                        "DALTON_FEISHU_APP_SECRET": "test-secret-not-real-new-06",
                    },
                    False,
                    None,
                ),
            ),
        )
        live_v = await resolve_credential_group("feishu_app")
        assert live_v.source == "vault_readonly"
        assert live_v.ready is True
        assert live_v.values["DALTON_FEISHU_APP_ID"] == "vault-new-id"
        assert get_credential_group("feishu_app").values["DALTON_FEISHU_APP_ID"] == "vault-new-id"

        # Vault error maps to source="vault_error", ready=False, empty values
        monkeypatch.setattr(
            snap_mod,
            "query_feishu_vault_pair_strict",
            create_autospec(
                orig_query_vault,
                return_value=(None, True, None),
            ),
        )
        err_v = await resolve_credential_group("feishu_app")
        assert err_v.source == "vault_error"
        assert err_v.ready is False
        assert dict(err_v.values) == {}
        assert feishu_app_ready() is False

    def test_tristate_explicit_false_overrides_everflow_default_and_legacy_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _clean_cap_env(monkeypatch, app_env="dalton")
        monkeypatch.setenv("CHANNEL_GATEWAY_URL", "http://127.0.0.1:8962")
        assert has_capability(CapabilityId.CHANNEL_GATEWAY) is True

        # Explicit "false" persisted by tri-state switch overrides legacy env & Everflow default
        monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "false")
        assert has_capability(CapabilityId.CHANNEL_GATEWAY) is False
        assert has_capability(CapabilityId.CHANNEL_FEISHU) is False

    @pytest.mark.asyncio
    async def test_deployment_credentials_and_integration_url_public_contract_signatures(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.dalton.deployment_credentials import (
            feishu_app_ready,
            get_credential_group,
            google_oauth_ready,
            resolve_credential_group,
        )
        from src.dalton.deployment_credentials import snapshot as snap_mod
        from src.dalton.integrations.constants import (
            FEISHU_INTEGRATION_EVENTS_PATH,
            GOOGLE_OAUTH_CALLBACK_PATH,
            build_feishu_integration_events_url,
            build_integration_redirect_uri,
        )

        # Verify exact parameter lists matching design §2.3 and lane 82 §4.3
        def _param_names(fn: Any) -> list[str]:
            return list(inspect.signature(fn).parameters.keys())

        assert _param_names(get_credential_group) == ["group_name"]
        assert _param_names(resolve_credential_group) == ["group_name"]
        assert _param_names(google_oauth_ready) == []
        assert _param_names(feishu_app_ready) == []
        assert _param_names(build_integration_redirect_uri) == ["provider"]
        assert _param_names(build_feishu_integration_events_url) == []

        monkeypatch.setenv("PUBLIC_APP_URL", "https://research.example.com")
        monkeypatch.setattr(
            snap_mod,
            "query_feishu_vault_pair_strict",
            create_autospec(
                snap_mod.query_feishu_vault_pair_strict,
                return_value=(None, False, None),
            ),
        )

        g_res = get_credential_group(group_name="google_oauth")
        assert g_res.group == "google_oauth"
        assert g_res.source == "unset"

        f_res = await resolve_credential_group(group_name="feishu_app")
        assert f_res.group == "feishu_app"
        assert f_res.source == "unset"

        assert google_oauth_ready() is False
        assert feishu_app_ready() is False
        assert (
            build_integration_redirect_uri("google")
            == f"https://research.example.com{GOOGLE_OAUTH_CALLBACK_PATH}"
        )
        assert (
            build_feishu_integration_events_url()
            == f"https://research.example.com{FEISHU_INTEGRATION_EVENTS_PATH}"
        )

    @pytest.mark.asyncio
    async def test_resolve_credential_group_reevaluates_when_snapshot_changes_during_vault_await(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.dalton.deployment_credentials import resolve_credential_group
        from src.dalton.deployment_credentials import snapshot as snap_mod
        from src.dalton.deployment_credentials.snapshot import (
            build_snapshot,
            get_active_snapshot,
            set_active_snapshot,
            update_active_snapshot_vault,
        )

        initial_snap = build_snapshot(3, {}, feishu_vault_pair=None, feishu_vault_error=False)
        set_active_snapshot(initial_snap)

        async def _swap_snapshot_during_vault_query():
            # Simulate a concurrent refresh saving feishu_app (revision + 1) while awaiting Vault.
            set_active_snapshot(
                build_snapshot(
                    4,
                    {
                        "DALTON_FEISHU_APP_ID": "saved-fresh-app-id",
                        "DALTON_FEISHU_APP_SECRET": "test-secret-not-real-fresh-07",
                    },
                    feishu_vault_pair=None,
                    feishu_vault_error=False,
                )
            )
            return (
                {
                    "DALTON_FEISHU_APP_ID": "vault-stale-app-id",
                    "DALTON_FEISHU_APP_SECRET": "test-secret-not-real-stale-08",
                },
                False,
                None,
            )

        monkeypatch.setattr(
            snap_mod,
            "query_feishu_vault_pair_strict",
            create_autospec(
                snap_mod.query_feishu_vault_pair_strict,
                side_effect=_swap_snapshot_during_vault_query,
            ),
        )

        res = await resolve_credential_group(group_name="feishu_app")
        assert res.source == "saved"
        assert res.revision == 4
        assert res.ready is True
        assert res.values["DALTON_FEISHU_APP_ID"] == "saved-fresh-app-id"
        # New snapshot's Vault slot must remain untouched.
        current = get_active_snapshot()
        assert current.revision == 4
        assert current.feishu_vault_pair is None
        assert current.feishu_vault_error is False
        assert (
            update_active_snapshot_vault(
                {"DALTON_FEISHU_APP_ID": "late", "DALTON_FEISHU_APP_SECRET": "late-secret"},
                feishu_vault_error=False,
                expected=initial_snap,
            )
            is None
        )
        assert get_active_snapshot() is current

    @pytest.mark.asyncio
    async def test_resolve_credential_group_concurrent_vault_rotation_returns_new_value_and_rejects_older_slot_write(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.dalton.deployment_credentials import (
            get_credential_group,
            resolve_credential_group,
        )
        from src.dalton.deployment_credentials import snapshot as snap_mod
        from src.dalton.deployment_credentials.snapshot import (
            build_snapshot,
            get_active_snapshot,
            set_active_snapshot,
            update_active_snapshot_vault,
        )

        old_secret = "test-secret-not-real-vault-old-r301"
        new_secret = "test-secret-not-real-vault-new-r302"

        s0 = build_snapshot(3, {}, feishu_vault_pair=None, feishu_vault_error=False)
        set_active_snapshot(s0)

        first_entered = asyncio.Event()
        both_started = asyncio.Event()
        release_second = asyncio.Event()
        call_count = 0

        async def _vault_query_sequence():
            nonlocal call_count
            call_count += 1
            idx = call_count
            if idx == 1:
                first_entered.set()
                await both_started.wait()
                # First request finishes first with pre-rotation secret.
                return (
                    {
                        "DALTON_FEISHU_APP_ID": "cli_vault_old_r3",
                        "DALTON_FEISHU_APP_SECRET": old_secret,
                    },
                    False,
                    None,
                )
            if idx == 2:
                # Signal that both concurrent requests started from the same snapshot S0.
                both_started.set()
                await release_second.wait()
                # Vault rotated before second request finishes; its initial query sees rotated value.
                return (
                    {
                        "DALTON_FEISHU_APP_ID": "cli_vault_new_r3",
                        "DALTON_FEISHU_APP_SECRET": new_secret,
                    },
                    False,
                    None,
                )
            # Re-query triggered because snapshot changed while second request awaited.
            return (
                {
                    "DALTON_FEISHU_APP_ID": "cli_vault_new_r3",
                    "DALTON_FEISHU_APP_SECRET": new_secret,
                },
                False,
                None,
            )

        monkeypatch.setattr(
            snap_mod,
            "query_feishu_vault_pair_strict",
            create_autospec(
                snap_mod.query_feishu_vault_pair_strict,
                side_effect=_vault_query_sequence,
            ),
        )

        task_a = asyncio.create_task(resolve_credential_group(group_name="feishu_app"))
        await first_entered.wait()
        task_b = asyncio.create_task(resolve_credential_group(group_name="feishu_app"))

        res_a = await task_a
        assert res_a.source == "vault_readonly"
        assert res_a.values["DALTON_FEISHU_APP_ID"] == "cli_vault_old_r3"
        assert res_a.values["DALTON_FEISHU_APP_SECRET"] == old_secret
        s1 = get_active_snapshot()
        assert s1.version > s0.version

        # Now let task_b return after snapshot moved to s1.
        release_second.set()
        res_b = await task_b
        assert res_b.source == "vault_readonly"
        assert res_b.ready is True
        assert res_b.values["DALTON_FEISHU_APP_ID"] == "cli_vault_new_r3"
        assert res_b.values["DALTON_FEISHU_APP_SECRET"] == new_secret
        assert call_count == 3

        # Active snapshot slot now holds the rotated new secret, and older versions cannot overwrite it.
        s2 = get_active_snapshot()
        assert s2.version > s1.version
        active_group = get_credential_group("feishu_app")
        assert active_group.source == "vault_readonly"
        assert active_group.values["DALTON_FEISHU_APP_SECRET"] == new_secret

        assert (
            update_active_snapshot_vault(
                {
                    "DALTON_FEISHU_APP_ID": "cli_stale_overwrite",
                    "DALTON_FEISHU_APP_SECRET": old_secret,
                },
                feishu_vault_error=False,
                expected=s0,
            )
            is None
        )
        assert (
            update_active_snapshot_vault(
                {
                    "DALTON_FEISHU_APP_ID": "cli_stale_overwrite",
                    "DALTON_FEISHU_APP_SECRET": old_secret,
                },
                feishu_vault_error=False,
                expected=s1,
            )
            is None
        )
        assert get_active_snapshot() is s2

        # Same-or-newer snapshot version is accepted.
        updated_s3 = update_active_snapshot_vault(
            {
                "DALTON_FEISHU_APP_ID": "cli_vault_newest_r3",
                "DALTON_FEISHU_APP_SECRET": new_secret,
            },
            feishu_vault_error=False,
            expected=s2,
        )
        assert updated_s3 is not None
        assert updated_s3.version > s2.version
        assert get_active_snapshot() is updated_s3

    @pytest.mark.asyncio
    async def test_resolve_credential_group_second_query_rotation_and_requery_cap_uses_current_snapshot(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging

        from src.dalton.deployment_credentials import resolve_credential_group
        from src.dalton.deployment_credentials import snapshot as snap_mod
        from src.dalton.deployment_credentials.snapshot import (
            build_snapshot,
            get_active_snapshot,
            set_active_snapshot,
        )

        old_secret = "test-secret-not-real-r4-old-0001"
        rotated_secret = "test-secret-not-real-r4-rot-0002"
        newest_secret = "test-secret-not-real-r4-new-0003"
        saved_secret = "test-secret-not-real-r4-sav-0004"

        old_pair = {
            "DALTON_FEISHU_APP_ID": "cli_r4_old",
            "DALTON_FEISHU_APP_SECRET": old_secret,
        }
        rotated_pair = {
            "DALTON_FEISHU_APP_ID": "cli_r4_rotated",
            "DALTON_FEISHU_APP_SECRET": rotated_secret,
        }
        newest_pair = {
            "DALTON_FEISHU_APP_ID": "cli_r4_newest",
            "DALTON_FEISHU_APP_SECRET": newest_secret,
        }
        saved_pair = {
            "DALTON_FEISHU_APP_ID": "cli_r4_saved",
            "DALTON_FEISHU_APP_SECRET": saved_secret,
        }
        orig_query = snap_mod.query_feishu_vault_pair_strict

        with caplog.at_level(logging.DEBUG):
            # Case A: Snapshot advances during both query 1 and query 2 (rotation on 2nd query);
            # query 3 (2nd re-query) succeeds against the rotated snapshot.
            set_active_snapshot(build_snapshot(10, {}))
            calls_a = 0

            async def _query_rotates_during_second():
                nonlocal calls_a
                calls_a += 1
                if calls_a == 1:
                    set_active_snapshot(build_snapshot(11, {}, feishu_vault_pair=old_pair))
                    return old_pair, False, None
                if calls_a == 2:
                    set_active_snapshot(build_snapshot(12, {}, feishu_vault_pair=rotated_pair))
                    return old_pair, False, None
                return rotated_pair, False, None

            monkeypatch.setattr(
                snap_mod,
                "query_feishu_vault_pair_strict",
                create_autospec(
                    orig_query,
                    side_effect=_query_rotates_during_second,
                ),
            )
            res_a = await resolve_credential_group(group_name="feishu_app")
            assert calls_a == 3
            assert res_a.source == "vault_readonly"
            assert res_a.ready is True
            assert res_a.revision == 12
            assert dict(res_a.values) == rotated_pair

            # Case B: Snapshot keeps advancing across all 3 queries (initial + 2 re-queries);
            # slot write is rejected and result + revision come strictly from the current snapshot.
            set_active_snapshot(build_snapshot(20, {}))
            calls_b = 0

            async def _query_always_stale_vs_current():
                nonlocal calls_b
                calls_b += 1
                if calls_b == 1:
                    set_active_snapshot(build_snapshot(21, {}, feishu_vault_pair=old_pair))
                elif calls_b == 2:
                    set_active_snapshot(build_snapshot(22, {}, feishu_vault_pair=rotated_pair))
                else:
                    set_active_snapshot(build_snapshot(23, {}, feishu_vault_pair=newest_pair))
                return old_pair, False, None

            monkeypatch.setattr(
                snap_mod,
                "query_feishu_vault_pair_strict",
                create_autospec(
                    orig_query,
                    side_effect=_query_always_stale_vs_current,
                ),
            )
            res_b = await resolve_credential_group(group_name="feishu_app")
            assert calls_b == 3
            assert res_b.source == "vault_readonly"
            assert res_b.ready is True
            assert res_b.revision == 23
            assert dict(res_b.values) == newest_pair
            assert get_active_snapshot().revision == 23
            assert dict(get_active_snapshot().feishu_vault_pair or {}) == newest_pair

            # Case C: Source switches to saved during the final allowed re-query;
            # result + revision come strictly from the current saved snapshot.
            set_active_snapshot(build_snapshot(30, {}))
            calls_c = 0

            async def _query_switches_to_saved_on_final():
                nonlocal calls_c
                calls_c += 1
                if calls_c == 1:
                    set_active_snapshot(build_snapshot(31, {}, feishu_vault_pair=old_pair))
                elif calls_c == 2:
                    set_active_snapshot(build_snapshot(32, {}, feishu_vault_pair=rotated_pair))
                else:
                    set_active_snapshot(build_snapshot(33, saved_pair))
                return old_pair, False, None

            monkeypatch.setattr(
                snap_mod,
                "query_feishu_vault_pair_strict",
                create_autospec(
                    orig_query,
                    side_effect=_query_switches_to_saved_on_final,
                ),
            )
            res_c = await resolve_credential_group(group_name="feishu_app")
            assert calls_c == 3
            assert res_c.source == "saved"
            assert res_c.ready is True
            assert res_c.revision == 33
            assert dict(res_c.values) == saved_pair

        for secret in (old_secret, rotated_secret, newest_secret, saved_secret):
            assert secret not in caplog.text

    def test_feishu_event_group_ready_with_at_least_one_valid_key_when_sibling_invalid(
        self,
    ) -> None:
        from src.dalton.deployment_credentials import get_credential_group
        from src.dalton.deployment_credentials.snapshot import build_snapshot, set_active_snapshot

        set_active_snapshot(
            build_snapshot(
                5,
                {
                    "DALTON_FEISHU_ENCRYPT_KEY": "bad key with space",
                    "DALTON_FEISHU_VERIFICATION_TOKEN": "test-secret-not-real-evt-valid-09",
                },
            )
        )
        evt = get_credential_group(group_name="feishu_event")
        assert evt.source == "saved"
        assert evt.ready is True
        assert dict(evt.values) == {
            "DALTON_FEISHU_VERIFICATION_TOKEN": "test-secret-not-real-evt-valid-09",
        }

        # pair_required=True group still rejects the whole group if one key contains internal whitespace
        set_active_snapshot(
            build_snapshot(
                6,
                {
                    "DALTON_FEISHU_APP_ID": "cli_valid_id",
                    "DALTON_FEISHU_APP_SECRET": "abc def",
                },
            )
        )
        app_res = get_credential_group(group_name="feishu_app")
        assert app_res.source == "saved"
        assert app_res.ready is False
        assert dict(app_res.values) == {}


class TestUpstreamResearchSkillsGate:
    """Verify `langalpha-research` bundle and upstream `onboarding` hiding under Everflow."""

    _RETAINED_DALTON_SKILLS = (
        "dalton-comps-analysis",
        "dalton-idea-generation",
        "dalton-competitive-analysis",
        "dalton-check-model",
        "dalton-check-deck",
        "dalton-impact-analysis",
        "dalton-company-profile",
        "dalton-portfolio-diagnosis",
        "dalton-market-watch",
    )

    @pytest.mark.asyncio
    async def test_everflow_hides_upstream_research_bundle_and_onboarding_while_keeping_service_and_dalton(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ptc_agent.agent.middleware.skills.dalton_registry import (
            UPSTREAM_RESEARCH_BUNDLE_SKILLS,
            UPSTREAM_RESEARCH_GATED_SKILLS,
        )
        from ptc_agent.agent.middleware.skills.registry import (
            get_command_to_skill_map,
            get_skill,
            get_skill_registry,
            list_skills,
            skills_outside_sandbox,
        )
        from ptc_agent.config.plugins import bundled_skill_dirs, bundles
        from src.dalton.capabilities import (
            is_bundled_plugin_enabled_by_capability,
            is_upstream_research_skills_enabled,
        )
        from src.server.services.plugins.bundled import list_bundled

        _clean_cap_env(monkeypatch, app_env="dalton")
        assert is_upstream_research_skills_enabled() is False
        assert is_bundled_plugin_enabled_by_capability("langalpha-research") is False
        assert is_bundled_plugin_enabled_by_capability("langalpha-service") is True
        assert is_bundled_plugin_enabled_by_capability("langalpha-deliverables") is True
        assert is_bundled_plugin_enabled_by_capability("dalton") is True

        bundle_names = {b.name for b in bundles()}
        assert "langalpha_research" not in bundle_names
        assert {"langalpha_service", "langalpha_deliverables", "dalton"}.issubset(bundle_names)
        bundled_items = await list_bundled()
        assert "langalpha-research" not in {item.name for item in bundled_items}
        assert all("langalpha_research" not in str(d) for d in bundled_skill_dirs())

        listed_names = {s["name"] for s in list_skills()}
        active_registry = get_skill_registry()
        cmd_map = get_command_to_skill_map()
        outside = skills_outside_sandbox()

        for hidden_name in UPSTREAM_RESEARCH_GATED_SKILLS:
            assert get_skill(hidden_name) is None, hidden_name
            assert hidden_name not in active_registry, hidden_name
            assert hidden_name not in listed_names, hidden_name
            assert hidden_name not in cmd_map.values(), hidden_name
            assert hidden_name in outside, hidden_name
        assert "onboarding" in UPSTREAM_RESEARCH_GATED_SKILLS
        assert len(UPSTREAM_RESEARCH_BUNDLE_SKILLS) == 21

        # Non-research upstream bundles (service, deliverables) stay active
        for kept_upstream in ("run-workflow", "langalpha-doc", "order-execution", "xlsx", "pdf"):
            assert get_skill(kept_upstream) is not None, kept_upstream
            assert kept_upstream not in outside, kept_upstream

        # All 8 unflagged retained dalton-* skills stay active and synced to sandbox;
        # dalton-market-watch follows the market_watch feature flag (Product Decision 1b).
        for dalton_name in self._RETAINED_DALTON_SKILLS:
            if dalton_name == "dalton-market-watch":
                assert dalton_name in get_skill_registry(feature_resolver=lambda key: True)
                continue
            assert get_skill(dalton_name) is not None, dalton_name
            assert dalton_name in listed_names, dalton_name
            assert dalton_name not in outside, dalton_name

    def test_core_and_explicit_override_enable_upstream_research_skills(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ptc_agent.agent.middleware.skills.dalton_registry import (
            SUPERSEDED_UPSTREAM_SKILLS,
            UPSTREAM_RESEARCH_CAPABILITY_GATED_SKILLS,
        )
        from ptc_agent.agent.middleware.skills.registry import (
            get_command_to_skill_map,
            get_skill,
            get_skill_registry,
            list_skills,
            skills_outside_sandbox,
        )
        from ptc_agent.config.plugins import bundles
        from src.dalton.capabilities import (
            effective_capabilities,
            is_bundled_plugin_enabled_by_capability,
            is_upstream_research_skills_enabled,
        )

        _clean_cap_env(monkeypatch, app_env="core")
        assert is_upstream_research_skills_enabled() is True
        assert "langalpha_research" in {b.name for b in bundles()}

        core_listed = {s["name"] for s in list_skills()}
        core_registry = get_skill_registry()
        core_cmds = get_command_to_skill_map()
        core_outside = skills_outside_sandbox()

        # Decision 1: all 9 SUPERSEDED_UPSTREAM_SKILLS stay hidden in Core too
        assert len(SUPERSEDED_UPSTREAM_SKILLS) == 9
        for sup_name in SUPERSEDED_UPSTREAM_SKILLS:
            assert get_skill(sup_name) is None, sup_name
            assert sup_name not in core_registry, sup_name
            assert sup_name not in core_listed, sup_name
            assert sup_name not in core_cmds.values(), sup_name
            assert sup_name in core_outside, sup_name

        # Non-superseded 12 research skills + onboarding stay enabled in Core
        assert len(UPSTREAM_RESEARCH_CAPABILITY_GATED_SKILLS) == 13
        for kept_name in UPSTREAM_RESEARCH_CAPABILITY_GATED_SKILLS:
            if kept_name == "market-watch":
                assert kept_name in get_skill_registry(feature_resolver=lambda k: True)
                continue
            assert get_skill(kept_name) is not None, kept_name
            if kept_name != "onboarding":
                assert kept_name in core_listed, kept_name
                assert kept_name not in core_outside, kept_name

        # Explicit override re-enables the 12+1 under Everflow, still hiding the 9 superseded
        _clean_cap_env(monkeypatch, app_env="dalton")
        monkeypatch.setenv("DALTON_CAP_UPSTREAM_RESEARCH_SKILLS", "true")
        assert is_upstream_research_skills_enabled() is True
        assert "langalpha_research" in {b.name for b in bundles()}
        assert get_skill("comps-analysis") is not None
        assert get_skill("onboarding") is not None
        for sup_name in SUPERSEDED_UPSTREAM_SKILLS:
            assert get_skill(sup_name) is None, sup_name

        # Pure OSS (DALTON_ENABLED=false): direct call, explicit effective_capabilities(),
        # and disabled_bundled_plugin_skill_names() all agree with registry availability
        from ptc_agent.config.plugins import disabled_bundled_plugin_skill_names

        _clean_cap_env(monkeypatch, app_env="dalton")
        monkeypatch.setenv("DALTON_ENABLED", "false")
        oss_caps = effective_capabilities()
        assert oss_caps == frozenset()
        assert is_upstream_research_skills_enabled() is True
        assert is_upstream_research_skills_enabled(capabilities=oss_caps) is True
        assert is_bundled_plugin_enabled_by_capability("langalpha-research") is True
        assert is_bundled_plugin_enabled_by_capability("langalpha-research", capabilities=oss_caps) is True
        assert "langalpha_research" in {b.name for b in bundles()}
        oss_disabled = disabled_bundled_plugin_skill_names()
        assert "onboarding" not in oss_disabled
        assert "comps-analysis" not in oss_disabled
        assert "research-conventions" not in oss_disabled
        # Core explicit override disabling upstream_research_skills hides the 12+1
        _clean_cap_env(monkeypatch, app_env="core")
        monkeypatch.setenv("DALTON_CAP_UPSTREAM_RESEARCH_SKILLS", "false")
        assert is_upstream_research_skills_enabled() is False
        core_off_disabled = disabled_bundled_plugin_skill_names()
        assert {"comps-analysis", "research-conventions", "onboarding"}.issubset(core_off_disabled)

    def test_dalton_market_watch_injects_body_and_instruction_in_everflow(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import ptc_agent.agent.middleware.skills.registry as reg_mod
        from ptc_agent.agent.middleware.skills.content import SkillRequest, build_skill_content

        _clean_cap_env(monkeypatch, app_env="dalton")
        monkeypatch.setattr(reg_mod, "is_feature_enabled_system", lambda key: key == "market_watch")

        instruction = (
            "Market watch mode is on for this message. If the central tickers are not yet "
            "registered, register them with watch_market."
        )
        # Upstream market-watch is blocked in Everflow
        assert build_skill_content([SkillRequest("market-watch", instruction)]) is None
        # Dalton replacement loads cleanly and carries the watch instruction
        loaded = build_skill_content([SkillRequest("dalton-market-watch", instruction)])
        assert loaded is not None
        assert loaded.loaded_skill_names == ["dalton-market-watch"]
        assert f"[Instruction: {instruction}]" in loaded.content
        assert "dalton-conventions" in loaded.content

    @pytest.mark.asyncio
    async def test_sandbox_sync_excludes_hidden_and_prunes_upgraded_platform_lock_while_keeping_user_skills(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        import hashlib
        import os
        import shutil
        import subprocess
        from types import SimpleNamespace

        from ptc_agent.agent.middleware.skills.lock import LOCK_FILE_VERSION
        from ptc_agent.config.plugins import (
            bundled_skill_dirs,
            disabled_bundled_plugin_skill_dirs,
        )
        from ptc_agent.core.paths import SandboxLayout
        from ptc_agent.core.sandbox.assets import _collect_local_skill_names, _prune_remote_skills
        from ptc_agent.core.sandbox.ptc_sandbox import PTCSandbox

        _clean_cap_env(monkeypatch, app_env="dalton")

        # 1. Fresh sandbox sync: local skill set excludes all 21 upstream research skills & onboarding
        local_names = await _collect_local_skill_names(
            [str(d) for d in bundled_skill_dirs()],
            disabled=frozenset(),
        )
        assert "comps-analysis" not in local_names
        assert "research-conventions" not in local_names
        assert "onboarding" not in local_names
        assert "dalton-comps-analysis" in local_names
        assert "dalton-conventions" in local_names

        def _make_shell_sandbox(work_dir: Path) -> Any:
            skills_dir = Path(SandboxLayout(str(work_dir)).skills)
            skills_dir.mkdir(parents=True, exist_ok=True)
            sandbox = create_autospec(PTCSandbox, instance=True)
            sandbox._work_dir = str(work_dir)
            sandbox.layout = SandboxLayout(str(work_dir))
            sandbox.mcp_registry = None

            class _LocalRuntime:
                async def upload_file(self, content: bytes, dest_path: str) -> None:
                    dest = Path(dest_path)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(content)

                async def exec(self, command: str, *args: Any, env: dict[str, str] | None = None, **kwargs: Any) -> Any:
                    proc = subprocess.run(
                        command,
                        shell=True,
                        capture_output=True,
                        text=True,
                        check=False,
                        env={**os.environ, **(env or {})},
                    )
                    return SimpleNamespace(
                        stdout=proc.stdout, stderr=proc.stderr, exit_code=proc.returncode
                    )

            sandbox.runtime = _LocalRuntime()

            async def _als_directory(path: str) -> list[dict[str, Any]]:
                base = Path(path)
                if not base.is_dir():
                    return []
                return [
                    {"name": p.name, "is_dir": p.is_dir(), "path": str(p)}
                    for p in sorted(base.iterdir())
                    if not p.name.startswith(".")
                ]

            async def _runtime_call(fn: Any, *args: Any, retry_policy: Any = None, **kwargs: Any) -> Any:
                return await fn(*args, **kwargs)

            sandbox.als_directory.side_effect = _als_directory
            sandbox._runtime_call.side_effect = _runtime_call
            return sandbox, skills_dir

        disabled_dirs = disabled_bundled_plugin_skill_dirs()
        comps_src = disabled_dirs["comps-analysis"][0]
        onboarding_src = disabled_dirs["onboarding"][0]

        # 2. Lock missing (None) + provenance proof:
        #    - comps-analysis: unmodified copy matching host bundle fingerprint -> pruned under flock
        #    - research-conventions: older platform copy matching remote_manifest -> pruned under flock
        #    - onboarding: user-modified copy with same name -> PRESERVED (never blind rm -rf)
        #    - untracked-legacy: unknown dir -> PRESERVED
        sandbox_a, skills_a = _make_shell_sandbox(tmp_path / "case_a")
        shutil.copytree(comps_src, skills_a / "comps-analysis")
        rc_dir = skills_a / "research-conventions"
        rc_dir.mkdir()
        old_rc_bytes = b"---\nname: research-conventions\ndescription: old platform copy\n---\nOld.\n"
        (rc_dir / "SKILL.md").write_bytes(old_rc_bytes)
        shutil.copytree(onboarding_src, skills_a / "onboarding")
        (skills_a / "onboarding" / "SKILL.md").write_text(
            "---\nname: onboarding\ndescription: user edited\n---\nMy custom onboarding notes.\n",
            encoding="utf-8",
        )
        (skills_a / "untracked-legacy").mkdir()
        (skills_a / "untracked-legacy" / "SKILL.md").write_text("custom", encoding="utf-8")

        remote_manifest = {
            "modules": {
                "skills": {
                    "files": {
                        "research-conventions/SKILL.md": hashlib.sha256(old_rc_bytes).hexdigest(),
                    }
                }
            }
        }
        warning_logs: list[str] = []
        import ptc_agent.core.sandbox.assets as assets_mod

        orig_warn = assets_mod.logger.warning
        monkeypatch.setattr(
            assets_mod.logger,
            "warning",
            lambda msg, *a, **kw: (warning_logs.append(f"{msg} {kw}"), orig_warn(msg, *a, **kw)),
        )
        failed_a = await _prune_remote_skills(
            sandbox_a,
            local_names,
            existing_lock=None,
            remote_manifest=remote_manifest,
        )
        assert failed_a == set()
        assert not (skills_a / "comps-analysis").exists()
        assert not (skills_a / "research-conventions").exists()
        # User-modified same-name directory & unknown directory are preserved with pending log!
        assert (skills_a / "onboarding" / "SKILL.md").is_file()
        assert "My custom onboarding notes." in (skills_a / "onboarding" / "SKILL.md").read_text(encoding="utf-8")
        assert (skills_a / "untracked-legacy" / "SKILL.md").is_file()
        assert any("cleanup pending" in m and "onboarding" in m for m in warning_logs)

        # 3. Lock present with partial entries:
        #    - comps-analysis: owner=platform in lock -> pruned under flock
        #    - onboarding: missing from lock AND modified by user -> PRESERVED
        #    - research-conventions: owner=user in lock -> PRESERVED even if content matches bundle
        sandbox_b, skills_b = _make_shell_sandbox(tmp_path / "case_b")
        shutil.copytree(comps_src, skills_b / "comps-analysis")
        shutil.copytree(onboarding_src, skills_b / "onboarding")
        (skills_b / "onboarding" / "user-extra.md").write_text("user notes", encoding="utf-8")
        shutil.copytree(disabled_dirs["research-conventions"][0], skills_b / "research-conventions")
        lock_b = {
            "comps-analysis": {"owner": "platform", "source": "platform", "sourceType": "platform"},
            "research-conventions": {"owner": "user", "source": "user/repo", "sourceType": "github"},
        }
        (skills_b / "skills-lock.json").write_text(
            json.dumps({"version": LOCK_FILE_VERSION, "skills": lock_b}),
            encoding="utf-8",
        )
        failed_b = await _prune_remote_skills(
            sandbox_b,
            local_names,
            existing_lock=lock_b,
            remote_manifest=None,
        )
        assert failed_b == set()
        assert not (skills_b / "comps-analysis").exists()
        assert (skills_b / "onboarding" / "user-extra.md").is_file()
        assert (skills_b / "research-conventions" / "SKILL.md").is_file()
        updated_lock = json.loads((skills_b / "skills-lock.json").read_text(encoding="utf-8"))["skills"]
        assert "comps-analysis" not in updated_lock
        assert "research-conventions" in updated_lock

    @pytest.mark.asyncio
    async def test_acquire_isolates_failed_hidden_skill_prune_and_retries_when_quarantine_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        import os
        import shutil
        import subprocess
        from contextlib import asynccontextmanager
        from types import SimpleNamespace

        import src.server.services.computer_manager._provisioning as prov_mod
        from ptc_agent.agent.middleware.skills.lock import LOCK_FILE_VERSION
        from ptc_agent.config.plugins import disabled_bundled_plugin_skill_dirs
        from ptc_agent.core.paths import SandboxLayout
        from ptc_agent.core.sandbox import assets as sandbox_assets
        from ptc_agent.core.sandbox.ptc_sandbox import PTCSandbox
        from src.server.services.computer_manager._provisioning import ProvisioningMixin
        from src.server.services.computer_manager._types import ComputerBinding

        _clean_cap_env(monkeypatch, app_env="dalton")

        monkeypatch.setattr(
            prov_mod,
            "sandbox_skill_sync_params",
            create_autospec(prov_mod.sandbox_skill_sync_params, return_value={}),
        )
        monkeypatch.setattr(
            prov_mod,
            "get_workspace_dir_names_for_computer",
            create_autospec(
                prov_mod.get_workspace_dir_names_for_computer, return_value=("proj",)
            ),
        )
        monkeypatch.setattr(
            prov_mod,
            "workspace_status",
            create_autospec(prov_mod.workspace_status, return_value="running"),
        )

        @asynccontextmanager
        async def _noop_sync_turn(_cid: str):
            yield

        monkeypatch.setattr(prov_mod, "sync_turn", _noop_sync_turn)

        work_dir = tmp_path / "acquire_sandbox"
        layout = SandboxLayout(str(work_dir))
        skills_dir = Path(layout.skills)
        skills_dir.mkdir(parents=True, exist_ok=True)
        comps_src = disabled_bundled_plugin_skill_dirs()["comps-analysis"][0]
        shutil.copytree(comps_src, skills_dir / "comps-analysis")
        (skills_dir / "my-custom-skill").mkdir()
        (skills_dir / "my-custom-skill" / "SKILL.md").write_text("user skill", encoding="utf-8")
        (skills_dir / "skills-lock.json").write_text(
            json.dumps(
                {
                    "version": LOCK_FILE_VERSION,
                    "skills": {
                        "comps-analysis": {"owner": "platform", "sourceType": "platform"},
                        "my-custom-skill": {"owner": "user", "sourceType": "github"},
                    },
                }
            ),
            encoding="utf-8",
        )

        class _LocalRuntime:
            async def upload_file(self, content: bytes, dest_path: str) -> None:
                dest = Path(dest_path)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)

            async def exec(self, command: str, *args: Any, env: dict[str, str] | None = None, **kwargs: Any) -> Any:
                proc = subprocess.run(
                    command,
                    shell=True,
                    capture_output=True,
                    text=True,
                    check=False,
                    env={**os.environ, **(env or {})},
                )
                return SimpleNamespace(
                    stdout=proc.stdout, stderr=proc.stderr, exit_code=proc.returncode
                )

        sandbox = create_autospec(PTCSandbox, instance=True)
        sandbox._work_dir = str(work_dir)
        sandbox.layout = layout
        sandbox.runtime = _LocalRuntime()
        sandbox.mcp_registry = None
        sandbox.vault_secrets = {}
        sandbox.installs_browser = False

        async def _runtime_call(fn: Any, *args: Any, retry_policy: Any = None, **kwargs: Any) -> Any:
            return await fn(*args, **kwargs)

        sandbox._runtime_call.side_effect = _runtime_call

        class _AcquireManager(ProvisioningMixin):
            config = SimpleNamespace(
                skills=SimpleNamespace(enabled=True, local_skill_dirs=lambda: [])
            )

            def _machine(self, _cid: str) -> Any:
                return SimpleNamespace(tool_views={})

            async def _vault_snapshot(self, *_args: Any, **_kwargs: Any) -> tuple[None, None, None]:
                return (None, None, None)

            @asynccontextmanager
            async def _held_workspace_folder(self, _ws_id: str):
                yield "proj"

            async def _layout_root_owner_dir(self, _binding: Any) -> str:
                return "proj"

            async def _stamp_layout_version(self, *_args: Any, **_kwargs: Any) -> None:
                return None

            async def _stamp_mcp_config_version(self, *_args: Any, **_kwargs: Any) -> None:
                return None

            async def _keep_computer_tokens(self, *_args: Any, **_kwargs: Any) -> None:
                return None

        mgr = _AcquireManager()
        binding = ComputerBinding(
            workspace_id="ws-1",
            computer_id="comp-1",
            kind="docker",
            root_dir=str(work_dir),
            provider_ref="sb-reuse",
        )

        # 1. Acquire catches HiddenSkillPruneError and isolates hidden skill into .hidden-skills/<name>
        sandbox.sync_sandbox_assets.side_effect = sandbox_assets.HiddenSkillPruneError(
            {"comps-analysis"}
        )
        res1 = await mgr._sync_project_assets(
            binding, "user-1", sandbox, reusing_sandbox=True
        )
        assert res1 is None
        assert not (skills_dir / "comps-analysis").exists()
        assert (Path(layout.skills).parent / ".hidden-skills" / "comps-analysis" / "SKILL.md").is_file()
        assert (skills_dir / "my-custom-skill" / "SKILL.md").is_file()

        # 2. When quarantine also fails, acquire logs error and does not raise so next acquire retries
        shutil.copytree(comps_src, skills_dir / "comps-analysis")
        error_logs: list[str] = []
        orig_error = prov_mod.logger.error
        monkeypatch.setattr(
            prov_mod.logger,
            "error",
            lambda msg, *a, **kw: (error_logs.append(str(msg)), orig_error(msg, *a, **kw)),
        )
        monkeypatch.setattr(
            sandbox_assets,
            "quarantine_failed_hidden_skills",
            create_autospec(
                sandbox_assets.quarantine_failed_hidden_skills,
                return_value=([], ["comps-analysis"]),
            ),
        )
        res2 = await mgr._sync_project_assets(
            binding, "user-1", sandbox, reusing_sandbox=True
        )
        assert res2 is None
        assert any("Failed to isolate hidden skills" in m and "comps-analysis" in m for m in error_logs)

        # 3. Next acquire succeeds when sync_sandbox_assets finishes cleanly
        sync_ok = SimpleNamespace(refreshed_modules=["skills"], forced=False, layout_version=4)
        sandbox.sync_sandbox_assets.side_effect = None
        sandbox.sync_sandbox_assets.return_value = sync_ok
        res3 = await mgr._sync_project_assets(
            binding, "user-1", sandbox, reusing_sandbox=True
        )
        assert res3 is sync_ok

    def test_shared_upstream_skills_render_capability_aware_cross_references(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from src.dalton.content_assembly import read_assembled_text

        xlsx_path = REPO_ROOT / "plugins/langalpha_deliverables/skills/xlsx/SKILL.md"
        order_path = REPO_ROOT / "plugins/langalpha_service/skills/order-execution/SKILL.md"

        # Everflow (upstream_research_skills off): routes to Dalton skills, no hidden upstream refs
        _clean_cap_env(monkeypatch, app_env="dalton")
        ef_xlsx = read_assembled_text(xlsx_path)
        ef_order = read_assembled_text(order_path)
        assert "DALTON-HOOK" not in ef_xlsx and "DALTON_CAP" not in ef_xlsx
        assert "DALTON-HOOK" not in ef_order and "DALTON_CAP" not in ef_order
        assert "dalton-model" in ef_xlsx and "dalton-comps-analysis" in ef_xlsx
        assert "`dcf-model`" not in ef_xlsx and "`3-statements`" not in ef_xlsx and "`comps-analysis`" not in ef_xlsx
        assert "`dalton-market-watch`" in ef_order
        assert "`dalton-thesis-delta`" in ef_order and "`dalton-agenda`" in ef_order
        assert "`market-watch`" not in ef_order and "`thesis-tracker`" not in ef_order

        # Core (upstream_research_skills on): preserves available upstream model & watch refs
        _clean_cap_env(monkeypatch, app_env="core")
        core_xlsx = read_assembled_text(xlsx_path)
        core_order = read_assembled_text(order_path)
        assert "`dcf-model`" in core_xlsx and "`3-statements`" in core_xlsx and "`comps-analysis`" in core_xlsx
        assert "`market-watch`" in core_order

        # Pure OSS (DALTON_ENABLED=false): also preserves upstream refs
        _clean_cap_env(monkeypatch, app_env="dalton")
        monkeypatch.setenv("DALTON_ENABLED", "false")
        oss_xlsx = read_assembled_text(xlsx_path)
        oss_order = read_assembled_text(order_path)
        assert "`dcf-model`" in oss_xlsx and "`3-statements`" in oss_xlsx and "`comps-analysis`" in oss_xlsx
        assert "`market-watch`" in oss_order and "`thesis-tracker`" in oss_order

    @pytest.mark.asyncio
    async def test_sandbox_sync_fails_and_retries_when_hidden_skill_prune_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        from unittest.mock import AsyncMock, patch

        from ptc_agent.config.core import (
            CoreConfig,
            DaytonaConfig,
            FilesystemConfig,
            LoggingConfig,
            MCPConfig,
            SandboxConfig,
            SecurityConfig,
        )
        from ptc_agent.core.project_context import ProjectContext
        from ptc_agent.core.sandbox.migration import CURRENT_LAYOUT_VERSION
        from ptc_agent.core.sandbox.ptc_sandbox import PTCSandbox
        from ptc_agent.core.sandbox.runtime import SandboxRuntime
        from tests.unit.core.sandbox.fake_provider import fake_provider

        _clean_cap_env(monkeypatch, app_env="dalton")

        config = CoreConfig(
            sandbox=SandboxConfig(daytona=DaytonaConfig(api_key="test-key")),
            security=SecurityConfig(),
            mcp=MCPConfig(servers=[]),
            logging=LoggingConfig(),
            filesystem=FilesystemConfig(),
        )
        with patch(
            "ptc_agent.core.sandbox.ptc_sandbox.create_provider",
            return_value=fake_provider(),
        ):
            sandbox = PTCSandbox(config=config)
        sandbox._work_dir = "/home/workspace"
        sandbox.mcp_registry = create_autospec(sandbox.mcp_registry, instance=True) if sandbox.mcp_registry is not None else type("Reg", (), {})()
        sandbox._compute_tool_schema_hash = lambda: "schema"
        runtime = create_autospec(SandboxRuntime, instance=True)
        runtime.working_dir = "/home/workspace"
        sandbox.runtime = runtime
        sandbox._wait_ready = AsyncMock()
        sandbox.ensure_sandbox_ready = AsyncMock()
        sandbox._prune_disabled_tool_modules = AsyncMock()
        sandbox._read_unified_manifest = AsyncMock(return_value=None)
        sandbox._install_tool_modules = AsyncMock()
        sandbox._start_internal_mcp_servers = AsyncMock()
        sandbox._write_unified_manifest = AsyncMock()
        sandbox._cleanup_legacy_manifests = AsyncMock()
        sandbox._upload_mcp_server_files_impl = AsyncMock(return_value=set())
        sandbox._prune_mcp_server_files = AsyncMock()
        sandbox._upload_internal_packages = AsyncMock()
        sandbox._download_skills_lock = AsyncMock(return_value=None)
        sandbox._upload_skills = AsyncMock(return_value=({}, set()))

        skill_dir = tmp_path / "skills" / "dalton-conventions"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("---\nname: dalton-conventions\n---\nBody.\n")
        project = ProjectContext("ws-1", "acme-ab12")

        # Attempt 1: prune fails on a hidden skill -> sync must fail and skip writing manifest
        sandbox._prune_remote_skills = AsyncMock(return_value={"comps-analysis"})
        with patch(
            "ptc_agent.core.sandbox.assets.run_layout_migrations",
            AsyncMock(return_value=CURRENT_LAYOUT_VERSION),
        ):
            with pytest.raises(RuntimeError, match="Failed to prune hidden/stale sandbox skills"):
                await sandbox.sync_sandbox_assets(
                    reusing_sandbox=True,
                    project=project,
                    skill_dirs=[str(tmp_path / "skills")],
                )
        sandbox._write_unified_manifest.assert_not_awaited()
        # _upload_skills still received failed_prunes so lock ownership is preserved for retry
        assert sandbox._upload_skills.await_args.kwargs["failed_prunes"] == {"comps-analysis"}

        # Attempt 2: prune succeeds on retry -> manifest is written cleanly
        sandbox._prune_remote_skills = AsyncMock(return_value=set())
        with patch(
            "ptc_agent.core.sandbox.assets.run_layout_migrations",
            AsyncMock(return_value=CURRENT_LAYOUT_VERSION),
        ):
            await sandbox.sync_sandbox_assets(
                reusing_sandbox=True,
                project=project,
                skill_dirs=[str(tmp_path / "skills")],
            )
        sandbox._write_unified_manifest.assert_awaited_once()
