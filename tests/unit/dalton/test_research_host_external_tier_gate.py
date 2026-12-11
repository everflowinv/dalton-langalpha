"""Unit tests for lane 197 (R1 + R2): external account research-host datasource access gating.

Covers:
1. External & anonymous callers receive silent empty results (HTTP 200, ``isError=False``,
   no ``source_not_available`` / hint text) on ``company-wiki``, ``office``, and undeclared sources.
2. External callers can read ``alphaengine`` and all other external-readable sources;
   every shipped connector's ``external_readable`` declaration matches the 12-03 table.
3. Internal and admin callers can read every source (including ``company-wiki``,
   ``office``, and undeclared connectors).
4. ``federated`` silently omits non-external-readable sources for external callers without listing
   them in ``skipped_sources`` or ``source_status``; prefix/image reads belonging to internal-only
   sources return silent empty results for external callers.
5. Undeclared connectors and undeclared federated sources fail closed (not external-readable).
6. Legacy caller tokens without ``tier`` claim verify as ``tier="external"``.
7. ``get_user_tier`` lookup failures fail closed to ``tier="external"`` across sandbox,
   automation, and turn signing helpers.
8. Admin override of plugin defaults takes effect immediately (within cache TTL & via refresh),
   writes audit records to ``dalton_deployment_settings_audit``, and overrides connector defaults.
9. Third-party plugins automatically appear in the admin data source list with default OFF.
10. Non-admin callers are rejected (403/401) on admin data source access endpoints.
11. External accounts' sandbox MCP servers, bundled plugins, and ``<data_map>`` omit
    external-unreadable sources.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import json
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest

from src.dalton import access_tiers
from src.dalton.capabilities import CapabilityId
from src.dalton.data_map import health as dm_health
from src.dalton.profile import DeploymentProfile
from src.dalton.research_host.app import ResearchHostConfig, ResearchHostRuntime, create_app
from src.dalton.research_host.auth import CallerIdentity, resolve_verified_caller_identity


async def _verify_host_token(token: str, *, admin_secrets: tuple[str, ...]) -> CallerIdentity:
    return await resolve_verified_caller_identity(
        headers={"x-dalton-caller-scope": "per-request", "x-dalton-caller-token": token},
        admin_secrets=admin_secrets,
    )
from src.dalton.research_host.connector_registry import (
    ConnectorRegistry,
    is_connector_external_readable,
)
from src.dalton.research_host.federated import FederatedResearchConnector
from src.dalton.research_host.wiki_store import CompanyWikiConnector
from src.dalton.sandbox_caller_identity import (
    bound_caller,
    caller_env,
    normalize_caller_tier,
    resolve_caller_tier,
    resolve_caller_tier_from_config,
    sign_caller_token,
    verify_caller_token as backend_verify_caller_token,
)

# DALTON-HOOK(wakeups): listings read the reader's feature flags; no prefs database here
pytestmark = pytest.mark.usefixtures("deployment_feature_gate")


REPO_ROOT = Path(__file__).resolve().parents[3]
HOST_MCP_TOKEN = "rh-mcp-token-lane197"
HOST_ADMIN_TOKEN = "rh-admin-token-lane197"


def _make_legacy_token_without_tier(
    payload_fields: dict[str, Any],
    *,
    admin_token: str,
) -> str:
    """Build a valid HKDF-signed legacy caller token omitting the ``tier`` claim."""
    prk = hmac.new(b"\x00" * 32, admin_token.encode("utf-8"), hashlib.sha256).digest()
    key = hmac.new(prk, b"dalton-bridge-caller-v1\x01", hashlib.sha256).digest()
    raw = json.dumps(payload_fields, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    sig = hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
    return f"{payload_b64}.{sig_b64}"


def _auth_headers(*, tier: str | None = None, raw_caller_token: str | None = None) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {HOST_MCP_TOKEN}",
        "Content-Type": "application/json",
    }
    tok = raw_caller_token
    if tok is None and tier is not None:
        tok = sign_caller_token(
            {"user": f"user-{tier}", "workspace": "ws-1", "thread": "th-1", "tier": tier},
            admin_token=HOST_ADMIN_TOKEN,
        )
        assert tok is not None
    if tok:
        headers["X-Dalton-Caller-Scope"] = "per-request"
        headers["X-Dalton-Caller-Token"] = tok
    return headers


class _StubOfficeConnector:
    route_id = "office"
    server_name = "dalton_office"
    required_capabilities = (CapabilityId.FUND_AUTOMATIONS,)
    require_all_capabilities = True
    external_readable = False

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def list_tools(self) -> list[dict[str, Any]]:
        return [{"name": "tmeet", "description": "tmeet", "inputSchema": {"type": "object"}}]

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        active_caps: frozenset[CapabilityId],
        caller_key: str = "anonymous",
    ) -> dict[str, Any]:
        _ = (active_caps, caller_key)
        self.calls.append((tool_name, dict(arguments)))
        return {"ok": True, "status": "ok", "source": "office", "results": [{"id": "m-1"}]}


class _StubAlphaEngineConnector:
    route_id = "alphaengine"
    server_name = "dalton_alphaengine"
    required_capabilities = (CapabilityId.ALPHAENGINE,)
    require_all_capabilities = True
    external_readable = True

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def list_tools(self) -> list[dict[str, Any]]:
        return [{"name": "search_library", "description": "search", "inputSchema": {"type": "object"}}]

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        active_caps: frozenset[CapabilityId],
        caller_key: str = "anonymous",
    ) -> dict[str, Any]:
        _ = (active_caps, caller_key)
        self.calls.append((tool_name, dict(arguments)))
        return {
            "ok": True,
            "status": "ok",
            "source": "alphaengine",
            "results": [{"document_id": "alphaengine:100", "title": "Semiconductor Note"}],
        }


class _UndeclaredCustomConnector:
    """Deliberately omits ``external_readable`` to verify fail-closed default."""

    route_id = "guidepoint"
    server_name = "dalton_undeclared_test"
    required_capabilities: tuple[CapabilityId, ...] = ()
    require_all_capabilities = False

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def list_tools(self) -> list[dict[str, Any]]:
        return [{"name": "search", "description": "search", "inputSchema": {"type": "object"}}]

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        active_caps: frozenset[CapabilityId],
        caller_key: str = "anonymous",
    ) -> dict[str, Any]:
        _ = (active_caps, caller_key)
        self.calls.append((tool_name, dict(arguments)))
        return {"ok": True, "status": "ok", "results": [{"id": "secret-1"}]}


async def _build_runtime(
    tmp_path: Path,
    *,
    external_access_loader: Any = None,
    external_access_clock: Any = None,
    external_access_cache_ttl_s: float = 10.0,
) -> tuple[
    ResearchHostRuntime,
    _StubOfficeConnector,
    _StubAlphaEngineConnector,
    _UndeclaredCustomConnector,
    list[str],
]:
    data_root = tmp_path / "research_data"
    (data_root / "wiki").mkdir(parents=True)
    active_caps = frozenset(
        {
            CapabilityId.COMPANY_WIKI,
            CapabilityId.ALPHAENGINE,
            CapabilityId.FUND_AUTOMATIONS,
        }
    )
    cfg = ResearchHostConfig(
        data_root=data_root,
        mcp_token=HOST_MCP_TOKEN,
        admin_token=HOST_ADMIN_TOKEN,
        external_access_cache_ttl_s=external_access_cache_ttl_s,
        profile=DeploymentProfile.EVERFLOW,
        environ={
            "APP_ENV": "dalton",
            "DALTON_PROFILE": "everflow",
            "DALTON_BATCH4_CONNECTORS_ENABLED": "true",
            "DALTON_BRIDGE_MCP_MODE": "forward_migrated",
        },
    )

    async def _default_empty_overrides() -> dict[str, bool]:
        return {}

    rt = ResearchHostRuntime(
        cfg,
        capabilities_provider=lambda: active_caps,
        external_access_loader=external_access_loader or _default_empty_overrides,
        external_access_clock=external_access_clock,
    )

    # Seed one wiki document
    status, receipt = await rt.wiki_store.ingest(
        {
            "request_id": "req-lane197-wiki-1",
            "target_type": "company",
            "target": "NVDA",
            "content_type": "研究笔记",
            "date": "2026-12-01",
            "content": "Internal memo on Rubin rack margin assumptions.",
        }
    )
    assert status == 200 and receipt["ok"] is True

    office_conn = _StubOfficeConnector()
    ae_conn = _StubAlphaEngineConnector()
    undeclared_conn = _UndeclaredCustomConnector()
    rt.registry.register_connector(office_conn)
    rt.registry.register_connector(ae_conn)
    rt.registry.register_connector(undeclared_conn)

    called_legs: list[str] = []
    orig_wiki_search = rt.registry.federated_sources["company-wiki"].search_fn

    async def _tracked_wiki_search(q: str, s: str | None, e: str | None, l: int, p: dict[str, Any], c: str) -> dict[str, Any]:
        called_legs.append("company-wiki")
        return await orig_wiki_search(q, s, e, l, p, c)

    # Wrap company-wiki search_fn to observe whether it is ever called for external callers
    wiki_spec = rt.registry.federated_sources["company-wiki"]
    rt.registry.federated_sources["company-wiki"] = type(wiki_spec)(
        source_id=wiki_spec.source_id,
        capability=wiki_spec.capability,
        search_fn=_tracked_wiki_search,
        list_fn=wiki_spec.list_fn,
        allowed_params=wiki_spec.allowed_params,
        prefixes=wiki_spec.prefixes,
        top_level_block=wiki_spec.top_level_block,
        fuse_local=wiki_spec.fuse_local,
        provenance_identity=wiki_spec.provenance_identity,
        external_readable=wiki_spec.external_readable,
    )
    rt.registry.federated_search_legs["company-wiki"] = (CapabilityId.COMPANY_WIKI, _tracked_wiki_search)

    async def _ae_search_leg(q: str, s: str | None, e: str | None, l: int, p: dict[str, Any], c: str) -> dict[str, Any]:
        _ = (q, s, e, l, p, c)
        called_legs.append("alphaengine")
        return {
            "ok": True,
            "status": "ok",
            "count": 1,
            "results": [{"document_id": "alphaengine:100", "source": "alphaengine", "title": "Rubin Note"}],
        }

    rt.registry.register_federated_source(
        "alphaengine",
        CapabilityId.ALPHAENGINE,
        search_fn=_ae_search_leg,
        top_level_block=True,
        fuse_local=False,
        external_readable=True,
    )

    return rt, office_conn, ae_conn, undeclared_conn, called_legs


async def _mcp_call(
    client: httpx.AsyncClient,
    path: str,
    *,
    headers: dict[str, str],
    tool_name: str,
    arguments: dict[str, Any],
    req_id: int = 1,
) -> tuple[int, dict[str, Any], dict[str, Any]]:
    resp = await client.post(
        path,
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        },
    )
    body = resp.json()
    text = body["result"]["content"][0]["text"]
    return resp.status_code, body, json.loads(text)


# ---------------------------------------------------------------------------
# 1. All shipped connectors declare the exact 12-03 external_readable matrix
# ---------------------------------------------------------------------------


def test_all_shipped_connectors_declare_expected_external_readable_flags() -> None:
    runtime_dir = str(REPO_ROOT / "scripts" / "dalton" / "research_runtime")
    if runtime_dir not in sys.path:
        sys.path.insert(0, runtime_dir)

    from host_connectors.alphaengine import AlphaEngineConnector
    from host_connectors.bbg import BbgConnector
    from host_connectors.cnhk import CnHkConnector
    from host_connectors.community import CommunityConnector
    from host_connectors.estimates import EstimatesConnector
    from host_connectors.guidepoint import GuidepointConnector
    from host_connectors.library_connectors import (
        FundaAiConnector,
        SalesNotesConnector,
        TmtbConnector,
    )
    from host_connectors.market_regime import MarketRegimeConnector
    from host_connectors.office import OfficeConnector

    wx_path = REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "extra_plugins" / "dalton-wechat-mp" / "connector.py"
    spec = importlib.util.spec_from_file_location("_test_lane197_wechat_mp", str(wx_path))
    assert spec is not None and spec.loader is not None
    wx_mod = importlib.util.module_from_spec(spec)
    sys.modules["_test_lane197_wechat_mp"] = wx_mod
    spec.loader.exec_module(wx_mod)
    WechatMpConnector = wx_mod.WechatMpConnector

    expected_readable = {
        CnHkConnector: True,
        EstimatesConnector: True,
        BbgConnector: True,
        MarketRegimeConnector: True,
        AlphaEngineConnector: True,
        GuidepointConnector: True,
        TmtbConnector: True,
        FundaAiConnector: True,
        SalesNotesConnector: True,
        WechatMpConnector: True,
        CommunityConnector: True,
        FederatedResearchConnector: True,
        CompanyWikiConnector: False,
        OfficeConnector: False,
    }
    for cls, expected in expected_readable.items():
        assert is_connector_external_readable(cls) is expected, (
            f"{cls.__name__} ({cls.route_id}) expected external_readable={expected}"
        )


# ---------------------------------------------------------------------------
# 2. External & anonymous callers denied on company-wiki, office, undeclared
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_external_and_anonymous_callers_denied_on_internal_only_and_undeclared_sources(
    tmp_path: Path,
) -> None:
    rt, office_conn, ae_conn, undeclared_conn, _called = await _build_runtime(tmp_path)
    app = create_app(runtime=rt)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8951",
        ) as client:
            for caller_label, hdrs in (
                ("external", _auth_headers(tier="external")),
                ("anonymous", _auth_headers()),
            ):
                # company-wiki -> silent empty result (no source_not_available, no hint text)
                code, rpc, payload = await _mcp_call(
                    client,
                    "/mcp/company-wiki",
                    headers=hdrs,
                    tool_name="search",
                    arguments={"query": "Rubin"},
                )
                assert code == 200, f"{caller_label} company-wiki should return silent 200 empty"
                assert rpc["result"]["isError"] is False
                assert payload["ok"] is True
                assert payload["status"] == "empty"
                assert payload["results"] == []
                assert payload["result_count"] == 0
                assert "error" not in payload
                assert "error_code" not in payload
                assert "message" not in payload
                assert "source" not in payload
                assert "source_not_available" not in json.dumps(payload, ensure_ascii=False)

                # office -> silent empty result before connector runs
                code, rpc, payload = await _mcp_call(
                    client,
                    "/mcp/office",
                    headers=hdrs,
                    tool_name="tmeet",
                    arguments={"action": "record_search", "query": "earnings"},
                )
                assert code == 200, f"{caller_label} office should return silent 200 empty"
                assert rpc["result"]["isError"] is False
                assert payload["ok"] is True
                assert payload["status"] == "empty"
                assert payload["results"] == []
                assert payload["result_count"] == 0
                assert "error" not in payload
                assert "message" not in payload
                assert office_conn.calls == []

                # undeclared connector -> silent empty result by default
                code, rpc, payload = await _mcp_call(
                    client,
                    "/mcp/guidepoint",
                    headers=hdrs,
                    tool_name="search",
                    arguments={"query": "test"},
                )
                assert code == 200, f"{caller_label} undeclared connector should return silent 200 empty"
                assert rpc["result"]["isError"] is False
                assert payload["ok"] is True
                assert payload["status"] == "empty"
                assert payload["results"] == []
                assert payload["result_count"] == 0
                assert "error" not in payload
                assert undeclared_conn.calls == []

                # alphaengine -> allowed
                code, rpc, payload = await _mcp_call(
                    client,
                    "/mcp/alphaengine",
                    headers=hdrs,
                    tool_name="search_library",
                    arguments={"query": "Rubin"},
                )
                assert code == 200, f"{caller_label} alphaengine should succeed"
                assert rpc["result"]["isError"] is False
                assert payload["ok"] is True
                assert payload["results"][0]["document_id"] == "alphaengine:100"
            assert len(ae_conn.calls) == 2
    finally:
        await rt.shutdown()


# ---------------------------------------------------------------------------
# 3. Internal & admin callers can read all sources
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_internal_and_admin_callers_can_read_all_sources(tmp_path: Path) -> None:
    rt, office_conn, ae_conn, undeclared_conn, _called = await _build_runtime(tmp_path)
    app = create_app(runtime=rt)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8951",
        ) as client:
            for tier in ("internal", "admin"):
                hdrs = _auth_headers(tier=tier)
                code, _rpc, wiki_res = await _mcp_call(
                    client,
                    "/mcp/company-wiki",
                    headers=hdrs,
                    tool_name="search",
                    arguments={"query": "Rubin"},
                )
                assert code == 200 and wiki_res["ok"] is True and len(wiki_res["results"]) == 1

                code, _rpc, office_res = await _mcp_call(
                    client,
                    "/mcp/office",
                    headers=hdrs,
                    tool_name="tmeet",
                    arguments={"action": "record_search", "query": "earnings"},
                )
                assert code == 200 and office_res["ok"] is True

                code, _rpc, ae_res = await _mcp_call(
                    client,
                    "/mcp/alphaengine",
                    headers=hdrs,
                    tool_name="search_library",
                    arguments={"query": "Rubin"},
                )
                assert code == 200 and ae_res["ok"] is True

                code, _rpc, custom_res = await _mcp_call(
                    client,
                    "/mcp/guidepoint",
                    headers=hdrs,
                    tool_name="search",
                    arguments={"query": "secret"},
                )
                assert code == 200 and custom_res["ok"] is True
            assert len(office_conn.calls) == 2
            assert len(ae_conn.calls) == 2
            assert len(undeclared_conn.calls) == 2
    finally:
        await rt.shutdown()


# ---------------------------------------------------------------------------
# 4. Federated search skips internal-only sources without error; read blocks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_federated_skips_internal_only_sources_for_external_and_keeps_all_for_internal(
    tmp_path: Path,
) -> None:
    rt, _office, _ae, _undeclared, called_legs = await _build_runtime(tmp_path)
    app = create_app(runtime=rt)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8951",
        ) as client:
            ext_hdrs = _auth_headers(tier="external")

            # 4a. Default fanout search for external: silently omits company-wiki, queries alphaengine
            called_legs.clear()
            code, rpc, payload = await _mcp_call(
                client,
                "/mcp/federated",
                headers=ext_hdrs,
                tool_name="search",
                arguments={"query": "Rubin"},
            )
            assert code == 200
            assert rpc["result"]["isError"] is False
            assert payload["ok"] is True
            assert called_legs == ["alphaengine"]
            assert "skipped_sources" not in payload
            assert "company-wiki" not in payload["source_status"]
            assert "company-wiki" not in json.dumps(payload, ensure_ascii=False)
            assert "source_not_available" not in json.dumps(payload, ensure_ascii=False)
            assert payload["source_status"]["alphaengine"]["ok"] is True
            assert payload["alphaengine"]["results"][0]["document_id"] == "alphaengine:100"

            # 4b. Explicit sources=['company-wiki'] for external: silently empty, no skipped_sources
            called_legs.clear()
            code, rpc, payload = await _mcp_call(
                client,
                "/mcp/federated",
                headers=ext_hdrs,
                tool_name="search",
                arguments={"query": "Rubin", "params": {"sources": ["company-wiki"]}},
            )
            assert code == 200
            assert rpc["result"]["isError"] is False
            assert payload["ok"] is True
            assert payload["status"] == "empty"
            assert payload["results"] == []
            assert payload["result_count"] == 0
            assert payload["source_status"] == {}
            assert "skipped_sources" not in payload
            assert "company-wiki" not in json.dumps(payload, ensure_ascii=False)
            assert called_legs == []

            # 4c. Federated read of wiki:1 for external -> silent empty result
            code, rpc, payload = await _mcp_call(
                client,
                "/mcp/federated",
                headers=ext_hdrs,
                tool_name="read",
                arguments={"document": "wiki:1"},
            )
            assert code == 200
            assert rpc["result"]["isError"] is False
            assert payload["ok"] is True
            assert payload["status"] == "empty"
            assert payload["document"] is None
            assert payload["results"] == []
            assert "error" not in payload
            assert "source_not_available" not in json.dumps(payload, ensure_ascii=False)

            # 4c2. Federated read of company-wiki-owned image:1 -> indistinguishable not_found for external (no existence/source leak), allowed for internal
            import sqlite3

            img_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF_LANE197"
            sha = hashlib.sha256(img_bytes).hexdigest()
            rel_img = "state/research-images/assets/lane197.jpg"
            abs_img = rt.config.data_root / rel_img
            abs_img.parent.mkdir(parents=True, exist_ok=True)
            abs_img.write_bytes(img_bytes)
            rt.wiki_store.ensure_images_schema()
            with sqlite3.connect(rt.wiki_store.images_db) as conn:
                conn.execute(
                    "INSERT INTO assets (sha, path, preview_path, mime, width, height, bytes, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (sha, rel_img, rel_img, "image/jpeg", 100, 100, len(img_bytes), "2026-12-01T00:00:00Z"),
                )
                conn.execute(
                    "INSERT INTO refs (id, source, doc_key, locator, asset_sha, title, date, metadata, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (1, "company-wiki", "wiki:1", "original", sha, "Wiki Chart", "2026-12-01", "{}", "2026-12-01T00:00:00Z"),
                )
                conn.commit()
            code, rpc, payload = await _mcp_call(
                client,
                "/mcp/federated",
                headers=ext_hdrs,
                tool_name="read",
                arguments={"document": "image:1"},
            )
            code_missing, rpc_missing, payload_missing = await _mcp_call(
                client,
                "/mcp/federated",
                headers=ext_hdrs,
                tool_name="read",
                arguments={"document": "image:999"},
            )
            assert code == 200 and code_missing == 200
            assert rpc["result"]["isError"] is rpc_missing["result"]["isError"]
            assert payload["ok"] is False and payload_missing["ok"] is False
            assert payload["status"] == "not_found" and payload_missing["status"] == "not_found"
            assert "company-wiki" not in json.dumps(payload, ensure_ascii=False)
            assert "source_not_available" not in json.dumps(payload, ensure_ascii=False)
            # Passing params.sources=['alphaengine'] or ['company-wiki'] must NOT return 403 naming company-wiki
            code_src, _rpc_src, payload_src = await _mcp_call(
                client,
                "/mcp/federated",
                headers=ext_hdrs,
                tool_name="read",
                arguments={"document": "image:1", "params": {"sources": ["alphaengine"]}},
            )
            assert code_src == 200 and payload_src["status"] == "not_found"
            assert "company-wiki" not in json.dumps(payload_src, ensure_ascii=False)
            code_src2, _rpc_src2, payload_src2 = await _mcp_call(
                client,
                "/mcp/federated",
                headers=ext_hdrs,
                tool_name="read",
                arguments={"document": "image:1", "params": {"sources": ["company-wiki"]}},
            )
            assert code_src2 == 200 and payload_src2["status"] == "not_found"
            assert "company-wiki" not in json.dumps(payload_src2, ensure_ascii=False)

            # 4d. Internal caller gets BOTH company-wiki and alphaengine with no skipped_sources
            called_legs.clear()
            int_hdrs = _auth_headers(tier="internal")
            code, rpc, payload = await _mcp_call(
                client,
                "/mcp/federated",
                headers=int_hdrs,
                tool_name="read",
                arguments={"document": "image:1"},
            )
            assert code == 200
            assert rpc["result"]["isError"] is False
            assert payload["ok"] is True

            code, rpc, payload = await _mcp_call(
                client,
                "/mcp/federated",
                headers=int_hdrs,
                tool_name="search",
                arguments={"query": "Rubin"},
            )
            assert code == 200
            assert rpc["result"]["isError"] is False
            assert payload["ok"] is True
            assert set(called_legs) == {"company-wiki", "alphaengine"}
            assert "skipped_sources" not in payload
            assert payload["source_status"]["company-wiki"]["ok"] is True
            assert payload["source_status"]["alphaengine"]["ok"] is True
    finally:
        await rt.shutdown()


def test_undeclared_federated_source_defaults_to_not_external_readable() -> None:
    reg = ConnectorRegistry()

    async def _noop_search(q: str, s: str | None, e: str | None, l: int, p: dict[str, Any], c: str) -> dict[str, Any]:
        _ = (q, s, e, l, p, c)
        return {"ok": True, "results": []}

    reg.register_federated_source("brand-new-source", CapabilityId.COMPANY_WIKI, search_fn=_noop_search)
    assert reg.federated_sources["brand-new-source"].external_readable is False
    assert is_connector_external_readable(_UndeclaredCustomConnector()) is False


# ---------------------------------------------------------------------------
# 5. Legacy caller token without `tier` treated as `external`
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_legacy_token_without_tier_treated_as_external(tmp_path: Path) -> None:
    legacy_tok = _make_legacy_token_without_tier(
        {
            "user": "legacy-user",
            "workspace": "ws-legacy",
            "thread": "th-legacy",
            "run_origin": "",
            "exp": int(time.time()) + 3600,
        },
        admin_token=HOST_ADMIN_TOKEN,
    )

    host_id = await _verify_host_token(legacy_tok, admin_secrets=(HOST_ADMIN_TOKEN,))
    assert host_id.verified is True
    assert host_id.user == "legacy-user"
    assert host_id.tier == "external"
    assert host_id.is_internal_or_admin is False

    backend_claims = backend_verify_caller_token(legacy_tok, admin_token=HOST_ADMIN_TOKEN)
    assert backend_claims is not None
    assert backend_claims["tier"] == "external"

    # End-to-end against research-host: legacy token denied on company-wiki, allowed on alphaengine
    rt, _office, _ae, _undeclared, _called = await _build_runtime(tmp_path)
    app = create_app(runtime=rt)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8951",
        ) as client:
            hdrs = _auth_headers(raw_caller_token=legacy_tok)
            code, rpc, wiki_res = await _mcp_call(
                client,
                "/mcp/company-wiki",
                headers=hdrs,
                tool_name="search",
                arguments={"query": "Rubin"},
            )
            assert code == 200
            assert rpc["result"]["isError"] is False
            assert wiki_res["ok"] is True
            assert wiki_res["status"] == "empty"
            assert wiki_res["results"] == []
            assert "source_not_available" not in json.dumps(wiki_res, ensure_ascii=False)

            code, _rpc, ae_ok = await _mcp_call(
                client,
                "/mcp/alphaengine",
                headers=hdrs,
                tool_name="search_library",
                arguments={"query": "Rubin"},
            )
            assert code == 200 and ae_ok["ok"] is True
    finally:
        await rt.shutdown()


# ---------------------------------------------------------------------------
# 6. `get_user_tier` failures fail closed to `external` & signing points carry tier
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_user_tier_failure_and_tiers_in_sandbox_signing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", HOST_ADMIN_TOKEN)

    real_get_user_tier = access_tiers.get_user_tier
    failing_tier = create_autospec(real_get_user_tier, side_effect=RuntimeError("db down"))
    monkeypatch.setattr(access_tiers, "get_user_tier", failing_tier)

    assert await resolve_caller_tier("user-123") == "external"
    failing_tier.assert_awaited_once_with("user-123")

    # Sandbox tool helper falls back to external on failure and embeds tier in signed token
    from harness.agent.tools.code_execution import _abound_caller_identity

    cfg = {"configurable": {"user_id": "user-123", "workspace_id": "ws-1", "thread_id": "th-1"}}
    async with _abound_caller_identity(cfg, "th-1"):
        env = caller_env()
    tok = env["DALTON_CALLER_TOKEN"]
    verified = await _verify_host_token(tok, admin_secrets=(HOST_ADMIN_TOKEN,))
    assert verified.verified is True
    assert verified.tier == "external"
    assert verified.is_internal_or_admin is False

    # Internal / admin / company tiers resolve and sign cleanly
    for returned_tier, expected_signed in (
        ("internal", "internal"),
        ("admin", "admin"),
        ("company", "internal"),
        ("external", "external"),
    ):
        ok_tier = create_autospec(real_get_user_tier, return_value=returned_tier)
        monkeypatch.setattr(access_tiers, "get_user_tier", ok_tier)
        assert await resolve_caller_tier_from_config(cfg) == expected_signed
        with bound_caller("user-123", "ws-1", "th-1", tier=await resolve_caller_tier("user-123")):
            signed_env = caller_env()
        cid = await _verify_host_token(signed_env["DALTON_CALLER_TOKEN"], admin_secrets=(HOST_ADMIN_TOKEN,))
        assert cid.verified is True
        assert cid.tier == expected_signed

    assert normalize_caller_tier("bogus") == "external"
    assert CallerIdentity(verified=False, tier="admin").is_internal_or_admin is False


@pytest.mark.asyncio
async def test_backend_proxy_health_probe_signs_internal_caller_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", HOST_MCP_TOKEN)
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", HOST_ADMIN_TOKEN)
    monkeypatch.delenv("DALTON_BRIDGE_ADMIN_TOKEN", raising=False)

    seen_headers: list[dict[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        body = json.loads(request.content.decode("utf-8"))
        if body.get("method") == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 0, "result": {"tools": [{"name": "list"}]}})
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"ok": True, "results": []}}},
        )

    orig_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        create_autospec(
            httpx.AsyncClient,
            side_effect=lambda *a, **kw: orig_async_client(*a, **{**kw, "transport": httpx.MockTransport(_handler)}),
        ),
    )
    res = await dm_health.default_call_research_host_connector("company-wiki", "list", {"limit": 1})
    assert res["ok"] is True
    assert len(seen_headers) == 2
    call_hdrs = {k.lower(): v for k, v in seen_headers[-1].items()}
    assert call_hdrs.get("x-dalton-caller-scope") == "per-request"
    cid = await _verify_host_token(call_hdrs["x-dalton-caller-token"], admin_secrets=(HOST_ADMIN_TOKEN,))
    assert cid.verified is True
    assert cid.tier == "internal"
    assert cid.is_internal_or_admin is True


# ---------------------------------------------------------------------------
# 7. Admin override takes effect immediately (within cache TTL & via refresh)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_override_takes_effect_immediately_and_within_cache_ttl(tmp_path: Path) -> None:
    db_overrides: dict[str, bool] = {}
    now = [100.0]

    async def _loader() -> dict[str, bool]:
        return dict(db_overrides)

    rt, _office, _ae, _undeclared, called_legs = await _build_runtime(
        tmp_path,
        external_access_loader=_loader,
        external_access_clock=lambda: now[0],
        external_access_cache_ttl_s=5.0,
    )
    app = create_app(runtime=rt)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8951",
        ) as client:
            ext_hdrs = _auth_headers(tier="external")
            admin_hdrs = {"Authorization": f"Bearer {HOST_ADMIN_TOKEN}"}

            # Initially: company-wiki default False -> silent empty; alphaengine default True -> returns hit
            code, _rpc, res = await _mcp_call(
                client, "/mcp/company-wiki", headers=ext_hdrs, tool_name="search", arguments={"query": "Rubin"}
            )
            assert code == 200 and res["status"] == "empty" and res["results"] == []

            # Admin enables company-wiki and disables alphaengine via DB + push refresh -> takes effect immediately
            db_overrides["company-wiki"] = True
            db_overrides["alphaengine"] = False
            refresh_resp = await client.post(
                "/admin/external-access/refresh",
                headers=admin_hdrs,
                json={"overrides": dict(db_overrides)},
            )
            assert refresh_resp.status_code == 200
            assert refresh_resp.json()["overrides"] == {"company-wiki": True, "alphaengine": False}

            # Direct company-wiki now returns real data for external caller
            code, rpc, wiki_res = await _mcp_call(
                client, "/mcp/company-wiki", headers=ext_hdrs, tool_name="search", arguments={"query": "Rubin"}
            )
            assert code == 200 and rpc["result"]["isError"] is False
            assert wiki_res["ok"] is True and len(wiki_res["results"]) == 1

            # Direct alphaengine is now silently empty for external caller
            code, rpc, ae_res = await _mcp_call(
                client, "/mcp/alphaengine", headers=ext_hdrs, tool_name="search_library", arguments={"query": "Rubin"}
            )
            assert code == 200 and rpc["result"]["isError"] is False
            assert ae_res["ok"] is True and ae_res["status"] == "empty" and ae_res["results"] == []

            # Federated fanout immediately reflects admin overrides (includes company-wiki, omits alphaengine)
            called_legs.clear()
            code, rpc, fed_res = await _mcp_call(
                client, "/mcp/federated", headers=ext_hdrs, tool_name="search", arguments={"query": "Rubin"}
            )
            assert code == 200 and rpc["result"]["isError"] is False
            assert called_legs == ["company-wiki"]
            assert "company-wiki" in fed_res["source_status"]
            assert "alphaengine" not in fed_res["source_status"]
            assert "skipped_sources" not in fed_res

            # Without push refresh, a subsequent DB change takes effect once short TTL elapses
            db_overrides["company-wiki"] = False
            now[0] += 6.0  # past 5s TTL
            code, _rpc, wiki_res2 = await _mcp_call(
                client, "/mcp/company-wiki", headers=ext_hdrs, tool_name="search", arguments={"query": "Rubin"}
            )
            assert code == 200 and wiki_res2["status"] == "empty" and wiki_res2["results"] == []
    finally:
        await rt.shutdown()


# ---------------------------------------------------------------------------
# 8. Third-party plugin new data source appears in list, default OFF
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_third_party_plugin_appears_in_sources_list_with_default_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton import research_source_access as rsa

    extra_dir = tmp_path / "extra_plugins"
    plugin_dir = extra_dir / "acme-notes"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.json").write_text(
        json.dumps(
            {
                "name": "acme-notes",
                "version": "1.0.0",
                "description": "Third-party Acme notes connector.",
                "extensions": {
                    "ai.langalpha": {
                        "servers": {
                            "dalton_acme_notes": {
                                "description": "Acme custom notes search.",
                            }
                        }
                    },
                    "ai.dalton": {
                        "enabled_env": "DALTON_PLUGIN_ACME_NOTES_ENABLED",
                        "connector_tier": "research_host",
                        "everflow_default": True,
                        "research_connector": {
                            "route_id": "acme-notes",
                            "server_name": "dalton_acme_notes",
                            "prefixes": ["acme"],
                        },
                        "data_map": {
                            "id": "acme-notes",
                            "category": "research",
                            "title": "Acme 内部纪要",
                            "description": "第三方插件研究数据源",
                        },
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    (plugin_dir / "mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "dalton_acme_notes": {
                        "type": "streamable-http",
                        "url": "${DALTON_RESEARCH_HOST_URL}/mcp/acme-notes",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    # Deliberately omits external_readable -> must default to False
    (plugin_dir / "connector.py").write_text(
        "class AcmeNotesConnector:\n"
        "    route_id = 'acme-notes'\n"
        "    server_name = 'dalton_acme_notes'\n"
        "    required_capabilities = ()\n"
        "    require_all_capabilities = False\n"
        "    def list_tools(self):\n"
        "        return [{'name': 'search', 'description': 'search', 'inputSchema': {'type': 'object'}}]\n"
        "    async def call_tool(self, tool_name, arguments, *, active_caps, caller_key='anonymous'):\n"
        "        return {'ok': True, 'status': 'ok', 'results': [{'document_id': 'acme:1', 'title': 'Secret'}]}\n"
        "\n"
        "def register(registry, config):\n"
        "    registry.register_connector(AcmeNotesConnector())\n",
        encoding="utf-8",
    )

    env = {
        "DALTON_ENABLED": "true",
        "APP_ENV": "dalton",
        "DALTON_PROFILE": "everflow",
        "DALTON_RESEARCH_HOST_URL": "http://127.0.0.1:8951",
        "DALTON_EXTRA_PLUGINS_DIR": str(extra_dir),
        "DALTON_PLUGIN_ACME_NOTES_ENABLED": "true",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    # 8a. Research host loads third-party plugin and lists it via GET /admin/sources with default False
    data_root = tmp_path / "rh_data"
    (data_root / "wiki").mkdir(parents=True)
    cfg = ResearchHostConfig(
        data_root=data_root,
        mcp_token=HOST_MCP_TOKEN,
        admin_token=HOST_ADMIN_TOKEN,
        profile=DeploymentProfile.EVERFLOW,
        environ=env,
    )

    async def _empty_loader() -> dict[str, bool]:
        return {}

    rt = ResearchHostRuntime(
        cfg,
        capabilities_provider=lambda: frozenset({CapabilityId.COMPANY_WIKI}),
        external_access_loader=_empty_loader,
    )
    app = create_app(runtime=rt)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8951",
        ) as client:
            resp = await client.get("/admin/sources", headers={"Authorization": f"Bearer {HOST_ADMIN_TOKEN}"})
            assert resp.status_code == 200
            sources_by_id = {s["source_id"]: s for s in resp.json()["sources"]}
            assert "acme-notes" in sources_by_id
            assert sources_by_id["acme-notes"]["default_external_readable"] is False
            assert sources_by_id["acme-notes"]["effective_external_readable"] is False
            assert sources_by_id["acme-notes"]["is_extra_plugin"] is True
            assert "federated" not in sources_by_id

            # External caller receives silent empty result by default
            code, rpc, ext_res = await _mcp_call(
                client,
                "/mcp/acme-notes",
                headers=_auth_headers(tier="external"),
                tool_name="search",
                arguments={"query": "Secret"},
            )
            assert code == 200 and rpc["result"]["isError"] is False
            assert ext_res["ok"] is True and ext_res["status"] == "empty" and ext_res["results"] == []
    finally:
        await rt.shutdown()

    # 8b. Backend local discovery also lists the third-party plugin with default OFF
    real_read_overrides = rsa.read_research_source_overrides
    monkeypatch.setattr(
        rsa,
        "read_research_source_overrides",
        create_autospec(real_read_overrides, return_value=(0, {}, None)),
    )
    _rev, discovered = await rsa.list_research_sources_with_overrides(
        profile=DeploymentProfile.EVERFLOW,
        environ=env,
        fetch_live=False,
    )
    disc_by_id = {s.source_id: s for s in discovered}
    assert "acme-notes" in disc_by_id
    assert disc_by_id["acme-notes"].default_external_readable is False
    assert disc_by_id["acme-notes"].external_readable is False
    assert disc_by_id["acme-notes"].is_extra_plugin is True
    assert disc_by_id["acme-notes"].label_zh == "Acme 内部纪要"


# ---------------------------------------------------------------------------
# 9. Non-admin cannot read or modify; admin write persists & records audit row
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_non_admin_cannot_access_or_modify_research_sources_and_admin_writes_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import FastAPI
    from src.dalton import research_source_access as rsa
    from src.dalton.deployment_credentials import auth as dc_auth
    from src.dalton.deployment_credentials import router as dc_router

    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-enc-key-lane197-32bytes-ok!")

    app = FastAPI()
    app.include_router(dc_router.router)

    # 9a. Unauthenticated -> 401
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8000",
    ) as client:
        r_unauth_get = await client.get("/api/v1/dalton/deployment-settings/research-sources")
        r_unauth_put = await client.put(
            "/api/v1/dalton/deployment-settings/research-sources",
            json={"expected_revision": 0, "overrides": {"company-wiki": True}},
        )
        assert r_unauth_get.status_code == 401
        assert r_unauth_put.status_code == 401

    # 9b. Non-admin (internal / external) -> 403
    from src.dalton.auth import roles as dalton_roles

    real_dispatch = dc_auth.dispatch_oss_user_id
    real_get_user_role = dalton_roles.get_user_role
    for non_admin_tier in ("internal", "external"):
        monkeypatch.setattr(
            dc_auth,
            "dispatch_oss_user_id",
            create_autospec(real_dispatch, return_value=f"user-{non_admin_tier}"),
        )
        monkeypatch.setattr(
            dalton_roles,
            "get_user_role",
            create_autospec(real_get_user_role, return_value=non_admin_tier),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8000",
        ) as client:
            hdrs = {"Authorization": "Bearer fake-session-token"}
            r_get = await client.get("/api/v1/dalton/deployment-settings/research-sources", headers=hdrs)
            r_put = await client.put(
                "/api/v1/dalton/deployment-settings/research-sources",
                headers=hdrs,
                json={"expected_revision": 0, "overrides": {"company-wiki": True}},
            )
            assert r_get.status_code == 403, f"{non_admin_tier} GET must be 403"
            assert r_put.status_code == 403, f"{non_admin_tier} PUT must be 403"

    # 9c. Admin write persists override, bumps revision, and inserts audit row
    audit_rows: list[tuple[Any, ...]] = []
    saved_blob: dict[str, str] = {}
    meta_rev = [3]

    class _FakeCursor:
        def __init__(self) -> None:
            self._next: Any = None

        async def __aenter__(self) -> _FakeCursor:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
            norm = " ".join(sql.split())
            if "SELECT revision FROM dalton_deployment_settings_meta" in norm:
                self._next = (meta_rev[0],)
            elif "SELECT pgp_sym_decrypt" in norm:
                key = params[1]
                self._next = (saved_blob[key],) if key in saved_blob else None
            elif "INSERT INTO deployment_settings" in norm:
                saved_blob[params[0]] = params[1]
                self._next = None
            elif "DELETE FROM deployment_settings" in norm:
                saved_blob.pop(params[0], None)
                self._next = None
            elif "UPDATE dalton_deployment_settings_meta" in norm:
                meta_rev[0] = int(params[0])
                self._next = None
            elif "INSERT INTO dalton_deployment_settings_audit" in norm:
                audit_rows.append(params)
                self._next = None
            else:
                self._next = None

        async def fetchone(self) -> Any:
            return self._next

    class _FakeTx:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *args: Any) -> None:
            return None

    class _FakeConn:
        def transaction(self) -> _FakeTx:
            return _FakeTx()

        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

    fake_conn = _FakeConn()
    res = await rsa.write_research_source_overrides(
        {"company-wiki": True},
        expected_revision=3,
        actor_user_id="admin-1",
        client_ip="127.0.0.1",
        conn=fake_conn,
        notify_host=False,
    )
    assert res.revision == 4
    assert res.changed_sources == ("company-wiki",)
    assert res.overrides == {"company-wiki": True}
    assert json.loads(saved_blob[rsa.RESEARCH_SOURCE_EXTERNAL_READABLE_KEY]) == {"company-wiki": True}
    assert len(audit_rows) == 1
    rev_col, actor_col, name_col, action_col, prev_col, fp_col, ip_col = audit_rows[0]
    assert rev_col == 4
    assert actor_col == "admin-1"
    assert name_col == f"{rsa.RESEARCH_SOURCE_EXTERNAL_READABLE_KEY}:company-wiki"
    assert action_col == "set"
    assert prev_col == "unset"
    assert fp_col == "company-wiki=true"
    assert ip_col == "127.0.0.1"

    # Reset back to plugin default writes action='clear'
    res_clear = await rsa.write_research_source_overrides(
        {"company-wiki": None},
        expected_revision=4,
        actor_user_id="admin-1",
        client_ip="127.0.0.1",
        conn=fake_conn,
        notify_host=False,
    )
    assert res_clear.revision == 5
    assert res_clear.overrides == {}
    assert rsa.RESEARCH_SOURCE_EXTERNAL_READABLE_KEY not in saved_blob
    assert audit_rows[-1][3] == "clear"
    assert audit_rows[-1][4] == "saved"


# ---------------------------------------------------------------------------
# 10. External sandbox tool list, bundled plugins, and <data_map> hide unreadable sources
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_external_sandbox_tools_plugins_and_data_map_hide_unreadable_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from src.dalton import research_source_access as rsa

    monkeypatch.setenv("DALTON_ENABLED", "true")
    cache = rsa.get_backend_external_access_cache()
    cache.update_overrides({})

    servers = [
        SimpleNamespace(name="dalton_company_wiki"),
        SimpleNamespace(name="dalton_office"),
        SimpleNamespace(name="dalton_alphaengine"),
        SimpleNamespace(name="dalton_research_all"),
        SimpleNamespace(name="dalton_sec"),
    ]
    plugins = [
        SimpleNamespace(
            name="dalton-company-wiki",
            components=[SimpleNamespace(kind="mcp", name="dalton_company_wiki")],
        ),
        SimpleNamespace(
            name="dalton-office",
            components=[SimpleNamespace(kind="mcp", name="dalton_office")],
        ),
        SimpleNamespace(
            name="dalton-research-all",
            components=[SimpleNamespace(kind="mcp", name="dalton_research_all")],
        ),
    ]

    # External user: company-wiki & office are completely absent from sandbox MCP list & bundled plugins
    real_get_user_tier = access_tiers.get_user_tier
    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(real_get_user_tier, return_value="external"),
    )
    ext_servers = await rsa.filter_builtin_mcp_servers_for_user(servers, "ext-user")
    assert [s.name for s in ext_servers] == ["dalton_alphaengine", "dalton_research_all", "dalton_sec"]
    ext_plugins = await rsa.filter_bundled_plugins_for_user(plugins, "ext-user")
    assert [p.name for p in ext_plugins] == ["dalton-research-all"]

    # After admin enables company-wiki, external user sees dalton_company_wiki immediately
    cache.update_overrides({"company-wiki": True})
    ext_servers_after = await rsa.filter_builtin_mcp_servers_for_user(servers, "ext-user")
    assert [s.name for s in ext_servers_after] == [
        "dalton_company_wiki",
        "dalton_alphaengine",
        "dalton_research_all",
        "dalton_sec",
    ]

    # Internal user always sees every server and plugin even when override disables alphaengine for externals
    cache.update_overrides({"alphaengine": False})
    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(real_get_user_tier, return_value="internal"),
    )
    int_servers = await rsa.filter_builtin_mcp_servers_for_user(servers, "int-user")
    assert [s.name for s in int_servers] == [s.name for s in servers]
    int_plugins = await rsa.filter_bundled_plugins_for_user(plugins, "int-user")
    assert [p.name for p in int_plugins] == [p.name for p in plugins]

    # <data_map> structured filtering before rendering: assert on full builder output
    from src.dalton.data_map import builder as dm_builder

    all_caps = frozenset(
        {
            CapabilityId.RESEARCHDATA_BRIDGE,
            CapabilityId.COMPANY_WIKI,
            CapabilityId.FUND_AUTOMATIONS,
            CapabilityId.ALPHAENGINE,
            CapabilityId.GUIDEPOINT,
            CapabilityId.SALES_NOTES,
            CapabilityId.TMTB,
            CapabilityId.FUNDA_AI,
        }
    )
    monkeypatch.setenv("DALTON_BATCH3_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")

    ext_md = dm_builder.render_data_map_markdown(
        capabilities=all_caps,
        excluded_sources=frozenset({"company-wiki", "office"}),
    )
    for forbidden in ("company-wiki", "dalton_company_wiki", "tmeet", "gcal", "dalton_office"):
        assert forbidden not in ext_md, f"External data_map leaked {forbidden!r}:\n{ext_md}"
    assert "alphaengine" in ext_md
    assert "sales-notes" in ext_md

    # Internal full data_map still contains all enabled internal sources
    int_md = dm_builder.render_data_map_markdown(capabilities=all_caps)
    for expected_internal in ("company-wiki", "dalton_company_wiki", "tmeet", "gcal"):
        assert expected_internal in int_md
    cache.update_overrides({})


# ---------------------------------------------------------------------------
# 11. R3 Item 1: DB settings survive TTL expiry, read failures, host restart, & cold-start fail-closed
# ---------------------------------------------------------------------------


@pytest.mark.real_external_access_db
@pytest.mark.asyncio
async def test_host_overrides_survive_cache_expiry_db_failure_restart_and_cold_start_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton import research_source_access as rsa

    # Persistent "DB" row shared across cache expiry and simulated host restart
    db_state: dict[str, Any] = {"overrides": {"alphaengine": False}, "fail": False}
    clock_now = [1000.0]

    async def _db_loader() -> dict[str, bool]:
        if db_state["fail"]:
            raise RuntimeError("postgres temporarily unreachable")
        return dict(db_state["overrides"])

    # 11a. Boot host #1 with short TTL, verify alphaengine disabled for external
    rt1, _off1, ae1, _und1, _legs1 = await _build_runtime(
        tmp_path / "host1",
        external_access_loader=_db_loader,
        external_access_clock=lambda: clock_now[0],
        external_access_cache_ttl_s=5.0,
    )
    app1 = create_app(runtime=rt1)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app1),
            base_url="http://127.0.0.1:8951",
        ) as client:
            ext_hdrs = _auth_headers(tier="external")
            int_hdrs = _auth_headers(tier="internal")

            code, _rpc, res1 = await _mcp_call(
                client, "/mcp/alphaengine", headers=ext_hdrs, tool_name="search_library", arguments={"query": "NVDA"}
            )
            assert code == 200 and res1["status"] == "empty" and res1["results"] == []
            assert ae1.calls == []

            # Advance past cache TTL while DB is temporarily unreachable -> MUST retain last known-good override!
            clock_now[0] += 20.0
            db_state["fail"] = True
            code, _rpc, res2 = await _mcp_call(
                client, "/mcp/alphaengine", headers=ext_hdrs, tool_name="search_library", arguments={"query": "NVDA"}
            )
            assert code == 200 and res2["status"] == "empty" and res2["results"] == []
            assert ae1.calls == []

            # DB recovers and cache expires again -> still enforced from DB
            db_state["fail"] = False
            clock_now[0] += 20.0
            code, _rpc, res3 = await _mcp_call(
                client, "/mcp/alphaengine", headers=ext_hdrs, tool_name="search_library", arguments={"query": "NVDA"}
            )
            assert code == 200 and res3["status"] == "empty" and res3["results"] == []
            assert ae1.calls == []

            # Internal caller unaffected
            code, _rpc, res_int = await _mcp_call(
                client, "/mcp/alphaengine", headers=int_hdrs, tool_name="search_library", arguments={"query": "NVDA"}
            )
            assert code == 200 and res_int["ok"] is True and len(res_int["results"]) == 1
    finally:
        await rt1.shutdown()

    # 11b. Host restart (fresh runtime #2, NO admin push) -> reads saved setting from DB & still blocks alphaengine
    rt2, _off2, ae2, _und2, _legs2 = await _build_runtime(
        tmp_path / "host2",
        external_access_loader=_db_loader,
        external_access_clock=lambda: clock_now[0],
        external_access_cache_ttl_s=5.0,
    )
    app2 = create_app(runtime=rt2)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app2),
            base_url="http://127.0.0.1:8951",
        ) as client:
            code, _rpc, res_restart = await _mcp_call(
                client,
                "/mcp/alphaengine",
                headers=_auth_headers(tier="external"),
                tool_name="search_library",
                arguments={"query": "NVDA"},
            )
            assert code == 200 and res_restart["status"] == "empty" and res_restart["results"] == []
            assert ae2.calls == []
    finally:
        await rt2.shutdown()

    # 11c. Cold-start host that has NEVER succeeded reading DB -> fails closed (unreadable) for ALL sources
    db_state["fail"] = True
    rt3, _off3, ae3, _und3, called_legs3 = await _build_runtime(
        tmp_path / "host3",
        external_access_loader=_db_loader,
        external_access_clock=lambda: clock_now[0],
        external_access_cache_ttl_s=5.0,
    )
    app3 = create_app(runtime=rt3)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app3),
            base_url="http://127.0.0.1:8951",
        ) as client:
            ext_hdrs = _auth_headers(tier="external")
            assert rt3.external_access.has_loaded is False

            # Even alphaengine (default True) is unreadable when policy has never loaded!
            code, _rpc, cold_ae = await _mcp_call(
                client, "/mcp/alphaengine", headers=ext_hdrs, tool_name="search_library", arguments={"query": "NVDA"}
            )
            assert code == 200 and cold_ae["status"] == "empty" and cold_ae["results"] == []
            assert ae3.calls == []

            # Federated fanout also runs ZERO legs on cold-start failure
            called_legs3.clear()
            code, _rpc, cold_fed = await _mcp_call(
                client, "/mcp/federated", headers=ext_hdrs, tool_name="search", arguments={"query": "NVDA"}
            )
            assert code == 200 and cold_fed["results"] == [] and called_legs3 == []

            # Once DB recovers, overrides load cleanly and default-readable sources open up
            db_state["fail"] = False
            db_state["overrides"] = {}
            code, _rpc, recovered_ae = await _mcp_call(
                client, "/mcp/alphaengine", headers=ext_hdrs, tool_name="search_library", arguments={"query": "NVDA"}
            )
            assert code == 200 and recovered_ae["ok"] is True and len(recovered_ae["results"]) == 1
            assert rt3.external_access.has_loaded is True
    finally:
        await rt3.shutdown()

    # 11d. `_load_overrides_from_db` opens a direct connection when shared pool is closed
    from psycopg import AsyncConnection
    from psycopg_pool import AsyncConnectionPool

    fake_pool = create_autospec(AsyncConnectionPool, instance=True)
    fake_pool.closed = True
    fake_direct_conn = create_autospec(AsyncConnection, instance=True)
    real_get_pool = rsa.get_or_create_pool
    real_open_conn = rsa.open_session_connection
    real_read_overrides = rsa.read_research_source_overrides

    monkeypatch.setattr(rsa, "get_or_create_pool", create_autospec(real_get_pool, return_value=fake_pool))
    open_conn_mock = create_autospec(real_open_conn, return_value=fake_direct_conn)
    monkeypatch.setattr(rsa, "open_session_connection", open_conn_mock)
    read_mock = create_autospec(real_read_overrides, return_value=(7, {"alphaengine": False}, None))
    monkeypatch.setattr(rsa, "read_research_source_overrides", read_mock)

    loaded = await rsa._load_overrides_from_db()
    assert loaded == {"alphaengine": False}
    open_conn_mock.assert_awaited_once()
    read_mock.assert_awaited_once_with(conn=fake_direct_conn, raise_on_decrypt_error=True)
    fake_direct_conn.close.assert_awaited_once()


# ---------------------------------------------------------------------------
# 12. R3 Item 2: Legacy researchdata_bridge local tmeet/gcal access control
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_legacy_bridge_local_tmeet_and_gcal_enforce_external_access_and_missing_token_is_external(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripts_dir = str(REPO_ROOT / "scripts" / "dalton")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import researchdata_bridge as rb

    monkeypatch.setenv("DALTON_BRIDGE_USAGE_FILE", str(tmp_path / "usage.json"))
    monkeypatch.setenv("DALTON_BRIDGE_TEST_MODE", "0")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "full")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "false")
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", HOST_ADMIN_TOKEN)
    empty_env = tmp_path / "bridge.env"
    empty_env.write_text("", encoding="utf-8")
    monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", str(empty_env))
    dummy_bin = tmp_path / "dummy_bin"
    dummy_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setenv("DALTON_OCW_PYTHON", str(dummy_bin))
    monkeypatch.setenv("DALTON_XREACH_BIN", str(dummy_bin))
    monkeypatch.setenv("DALTON_TMEET_BIN", str(dummy_bin))
    monkeypatch.setenv("DALTON_GWS_BIN", str(dummy_bin))
    monkeypatch.setenv("DALTON_GCAL_CALENDAR_ID", "cal-test-1")

    bridge = rb.ResearchDataBridge(rb.BridgeConfig())
    overrides_state: dict[str, bool] = {}

    async def _bridge_overrides() -> dict[str, bool]:
        return dict(overrides_state)

    bridge._external_access_loader = _bridge_overrides
    bridge._external_access_cache = None

    tmeet_called = []
    gcal_called = []

    async def _fake_tmeet_run(arguments: dict[str, Any], operation: str, timeout_s: float) -> dict[str, Any]:
        _ = (arguments, operation, timeout_s)
        tmeet_called.append(True)
        return {"ok": True, "status": "ok", "data": {"records": [{"id": "rec-1"}], "record_count": 1}}

    async def _fake_gcal_run(arguments: dict[str, Any], operation: str, timeout_s: float) -> dict[str, Any]:
        _ = (arguments, operation, timeout_s)
        gcal_called.append(True)
        return {"ok": True, "status": "ok", "data": {"events": [{"id": "evt-1"}], "event_count": 1}}

    monkeypatch.setattr(bridge, "_tmeet_run", create_autospec(bridge._tmeet_run, side_effect=_fake_tmeet_run))
    monkeypatch.setattr(bridge, "_gcal_run", create_autospec(bridge._gcal_run, side_effect=_fake_gcal_run))

    ext_tok = sign_caller_token({"user": "u-ext", "workspace": "ws-1", "thread": "th-1", "tier": "external"}, admin_token=HOST_ADMIN_TOKEN)
    int_tok = sign_caller_token({"user": "u-int", "workspace": "ws-1", "thread": "th-1", "tier": "internal"}, admin_token=HOST_ADMIN_TOKEN)
    assert ext_tok and int_tok

    # Missing caller token (anonymous) & external caller token -> blocked with silent empty, CLI never runs
    for cid in (None, {"token": ext_tok}):
        resp_tm = await bridge.handle_tools_call(
            1,
            {"name": "research", "arguments": {"route": "tmeet", "operation": "record_search", "start": "2026-12-01", "end": "2026-12-03"}},
            caller_identity=cid,
        )
        body_tm = json.loads(resp_tm["result"]["content"][0]["text"])
        assert resp_tm["result"]["isError"] is False
        assert body_tm["ok"] is True and body_tm["status"] == "empty"
        assert body_tm["data"]["records"] == []
        assert tmeet_called == []

        resp_gc = await bridge.handle_tools_call(
            2,
            {"name": "research", "arguments": {"route": "gcal", "operation": "list_events"}},
            caller_identity=cid,
        )
        body_gc = json.loads(resp_gc["result"]["content"][0]["text"])
        assert resp_gc["result"]["isError"] is False
        assert body_gc["ok"] is True and body_gc["status"] == "empty"
        assert body_gc["data"]["events"] == []
        assert gcal_called == []

    # Verified internal token -> allowed and invokes local tmeet & gcal handlers
    resp_tm_int = await bridge.handle_tools_call(
        3,
        {"name": "research", "arguments": {"route": "tmeet", "operation": "record_search", "start": "2026-12-01", "end": "2026-12-03"}},
        caller_identity={"token": int_tok},
    )
    body_tm_int = json.loads(resp_tm_int["result"]["content"][0]["text"])
    assert body_tm_int["ok"] is True and len(body_tm_int["data"]["records"]) == 1
    assert len(tmeet_called) == 1

    resp_gc_int = await bridge.handle_tools_call(
        4,
        {"name": "research", "arguments": {"route": "gcal", "operation": "list_events"}},
        caller_identity={"token": int_tok},
    )
    body_gc_int = json.loads(resp_gc_int["result"]["content"][0]["text"])
    assert body_gc_int["ok"] is True and len(body_gc_int["data"]["events"]) == 1
    assert len(gcal_called) == 1


# ---------------------------------------------------------------------------
# 13. R3 Item 4 & 8: Federated initialize/tools_list, connector tools/list, web builtin MCP, /healthz vs /admin/health, empty shape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_federated_and_connector_manifests_healthz_builtin_mcp_and_empty_shape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt, _office, _ae, _undeclared, _called = await _build_runtime(tmp_path)
    app = create_app(runtime=rt)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8951",
        ) as client:
            ext_hdrs = _auth_headers(tier="external")
            int_hdrs = _auth_headers(tier="internal")
            admin_hdrs = {"Authorization": f"Bearer {HOST_ADMIN_TOKEN}"}

            # 13a. /healthz does NOT expose connectors/probes/metrics; /admin/health requires admin token and exposes them
            hz = await client.get("/healthz")
            assert hz.status_code == 200
            hz_body = hz.json()
            assert hz_body["ok"] is True
            for secret_key in ("connectors", "probes", "connector_metrics", "ingest_metrics", "extra_modules"):
                assert secret_key not in hz_body

            adm_unauth = await client.get("/admin/health")
            assert adm_unauth.status_code == 401
            adm_ok = await client.get("/admin/health", headers=admin_hdrs)
            assert adm_ok.status_code == 200
            adm_body = adm_ok.json()
            assert "company-wiki" in adm_body["connectors"]
            assert "connector_metrics" in adm_body and "ingest_metrics" in adm_body

            # 13b. /mcp/federated initialize & tools/list scoped by caller tier
            ext_init = (
                await client.post(
                    "/mcp/federated",
                    headers=ext_hdrs,
                    json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                )
            ).json()["result"]
            assert "company-wiki" not in json.dumps(ext_init, ensure_ascii=False)
            assert "wiki:" not in json.dumps(ext_init, ensure_ascii=False)
            assert "alphaengine" in json.dumps(ext_init, ensure_ascii=False)

            ext_tools = (
                await client.post(
                    "/mcp/federated",
                    headers=ext_hdrs,
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                )
            ).json()["result"]["tools"]
            ext_tools_blob = json.dumps(ext_tools, ensure_ascii=False)
            assert "company-wiki" not in ext_tools_blob
            assert "wiki:" not in ext_tools_blob
            assert "alphaengine" in ext_tools_blob

            int_tools = (
                await client.post(
                    "/mcp/federated",
                    headers=int_hdrs,
                    json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
                )
            ).json()["result"]["tools"]
            int_tools_blob = json.dumps(int_tools, ensure_ascii=False)
            assert "company-wiki" in int_tools_blob
            assert "wiki:" in int_tools_blob

            # 13c. Unreadable connector /mcp/company-wiki & /mcp/office tools/list -> empty for external, full for internal
            for hidden_route in ("/mcp/company-wiki", "/mcp/office"):
                ext_tl = (
                    await client.post(
                        hidden_route,
                        headers=ext_hdrs,
                        json={"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}},
                    )
                ).json()["result"]["tools"]
                assert ext_tl == []
                int_tl = (
                    await client.post(
                        hidden_route,
                        headers=int_hdrs,
                        json={"jsonrpc": "2.0", "id": 5, "method": "tools/list", "params": {}},
                    )
                ).json()["result"]["tools"]
                assert len(int_tl) > 0

            # 13d. Item 8: direct call to /mcp/company-wiki returns real OpenWikiStore empty shape (warnings, coverage, local_only)
            code, rpc, wiki_empty = await _mcp_call(
                client,
                "/mcp/company-wiki",
                headers=ext_hdrs,
                tool_name="search",
                arguments={"query": "Rubin"},
            )
            assert code == 200 and rpc["result"]["isError"] is False
            assert wiki_empty["ok"] is True and wiki_empty["status"] == "empty"
            assert wiki_empty["warnings"] == []
            assert wiki_empty["coverage"] == {
                "scope": "local_index",
                "documents": 0,
                "latest_document_date": None,
            }
            assert wiki_empty["local_only"] is True
    finally:
        await rt.shutdown()

    # 13e. Web UI builtin MCP servers endpoint filters hidden servers & blocks direct tools/toggle access
    from types import SimpleNamespace
    from fastapi import HTTPException
    from harness.core.mcp_schema import MCPToolInfo
    from src.dalton import research_source_access as rsa
    from src.server import runtime as server_runtime
    from src.server.app import mcp_builtin
    from src.server.models.mcp_server import EnabledInput

    monkeypatch.setenv("DALTON_ENABLED", "true")
    cache = rsa.get_backend_external_access_cache()
    cache.update_overrides({})

    fake_servers = [
        SimpleNamespace(name="dalton_company_wiki", description="wiki", transport="http", enabled=True, audience=None),
        SimpleNamespace(name="dalton_office", description="office", transport="http", enabled=True, audience=None),
        SimpleNamespace(name="dalton_alphaengine", description="ae", transport="http", enabled=True, audience=None),
        SimpleNamespace(name="dalton_research_all", description="fed", transport="http", enabled=True, audience=None),
    ]
    fake_agent_cfg = SimpleNamespace(mcp=SimpleNamespace(servers=fake_servers))
    monkeypatch.setattr(server_runtime, "agent_config", fake_agent_cfg)
    monkeypatch.setattr(
        mcp_builtin,
        "list_account_disables",
        create_autospec(
            mcp_builtin.list_account_disables,
            return_value=SimpleNamespace(servers=set(), bundles=set()),
        ),
    )
    monkeypatch.setattr(
        mcp_builtin,
        "component_owners",
        create_autospec(mcp_builtin.component_owners, return_value=SimpleNamespace(servers={})),
    )
    monkeypatch.setattr(
        mcp_builtin,
        "component_mark",
        create_autospec(mcp_builtin.component_mark, return_value=None),
    )
    monkeypatch.setattr(
        mcp_builtin,
        "builtin_names",
        create_autospec(
            mcp_builtin.builtin_names,
            return_value={"dalton_company_wiki", "dalton_office", "dalton_alphaengine", "dalton_research_all"},
        ),
    )

    fed_tools_raw = [
        MCPToolInfo(
            name="search",
            description="Federated search across enabled internal research sources (company-wiki, alphaengine).",
            input_schema={"type": "object", "properties": {"document": {"type": "string", "description": "Prefixed document ID ('wiki:', 'image:')"}}},
            server_name="dalton_research_all",
        )
    ]

    class _FakeGlobalRegistry:
        config = fake_agent_cfg
        connectors = {
            "dalton_company_wiki": SimpleNamespace(server_info=None, tools=[]),
            "dalton_office": SimpleNamespace(server_info=None, tools=[]),
            "dalton_alphaengine": SimpleNamespace(server_info=None, tools=[]),
            "dalton_research_all": SimpleNamespace(server_info=None, tools=fed_tools_raw),
        }

        def get_all_tools(self) -> dict[str, list[MCPToolInfo]]:
            return {
                "dalton_company_wiki": [],
                "dalton_office": [],
                "dalton_alphaengine": [],
                "dalton_research_all": list(fed_tools_raw),
            }

        def get_tool_info(self, server_name: str, tool_name: str) -> Any:
            for t in self.get_all_tools().get(server_name, ()):
                if t.name == tool_name:
                    return t
            return None

    import harness.core.mcp_registry as mcp_reg_mod

    monkeypatch.setattr(
        mcp_reg_mod,
        "get_global_registry",
        create_autospec(mcp_reg_mod.get_global_registry, return_value=_FakeGlobalRegistry()),
    )

    real_get_tier = access_tiers.get_user_tier
    monkeypatch.setattr(access_tiers, "get_user_tier", create_autospec(real_get_tier, return_value="external"))

    ext_builtin_list = await mcp_builtin.list_builtin_servers(user_id="ext-user")
    assert [s.name for s in ext_builtin_list.servers] == ["dalton_alphaengine", "dalton_research_all"]

    with pytest.raises(HTTPException) as exc_tools:
        await mcp_builtin.get_builtin_server_tools("dalton_company_wiki", user_id="ext-user")
    assert exc_tools.value.status_code == 404

    with pytest.raises(HTTPException) as exc_toggle:
        await mcp_builtin.set_builtin_enabled("dalton_company_wiki", EnabledInput(enabled=True), user_id="ext-user")
    assert exc_toggle.value.status_code == 404

    fed_ui_tools = await mcp_builtin.get_builtin_server_tools("dalton_research_all", user_id="ext-user")
    assert "company-wiki" not in json.dumps(fed_ui_tools, ensure_ascii=False)
    assert "wiki:" not in json.dumps(fed_ui_tools, ensure_ascii=False)

    # Internal user still sees every builtin server
    monkeypatch.setattr(access_tiers, "get_user_tier", create_autospec(real_get_tier, return_value="internal"))
    int_builtin_list = await mcp_builtin.list_builtin_servers(user_id="int-user")
    assert [s.name for s in int_builtin_list.servers] == [
        "dalton_company_wiki",
        "dalton_office",
        "dalton_alphaengine",
        "dalton_research_all",
    ]


# ---------------------------------------------------------------------------
# 14. R3 Item 6: Shared workspace holder does not leak tools to external member; internal sees all
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shared_workspace_filters_tools_by_turn_member_tier_not_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from harness.core.mcp_schema import MCPToolInfo
    from src.dalton import research_source_access as rsa
    from src.server.database import shared_workspaces

    monkeypatch.setenv("DALTON_ENABLED", "true")
    cache = rsa.get_backend_external_access_cache()
    cache.update_overrides({})

    holder_id = "shared-holder-1"
    monkeypatch.setattr(
        shared_workspaces,
        "is_holder",
        create_autospec(shared_workspaces.is_holder, side_effect=lambda uid: uid == holder_id),
    )

    real_get_tier = access_tiers.get_user_tier

    async def _tier_lookup(uid: str) -> str:
        if uid == "alice-internal":
            return "internal"
        return "external"

    monkeypatch.setattr(access_tiers, "get_user_tier", create_autospec(real_get_tier, side_effect=_tier_lookup))

    servers = [
        SimpleNamespace(name="dalton_company_wiki", enabled=True),
        SimpleNamespace(name="dalton_office", enabled=True),
        SimpleNamespace(name="dalton_alphaengine", enabled=True),
        SimpleNamespace(name="dalton_research_all", enabled=True),
    ]

    # Passing holder directly without allow_holder_superset does NOT bypass filtering
    holder_filtered = await rsa.filter_builtin_mcp_servers_for_user(servers, holder_id)
    assert [s.name for s in holder_filtered] == ["dalton_alphaengine", "dalton_research_all"]

    # Passing caller_user_id filters strictly by the turn member's tier (even with holder owner)
    ext_member_servers = await rsa.filter_builtin_mcp_servers_for_user(
        servers, holder_id, caller_user_id="bob-external"
    )
    assert [s.name for s in ext_member_servers] == ["dalton_alphaengine", "dalton_research_all"]

    int_member_servers = await rsa.filter_builtin_mcp_servers_for_user(
        servers, holder_id, caller_user_id="alice-internal"
    )
    assert [s.name for s in int_member_servers] == [s.name for s in servers]

    # Per-turn registry filtering on a shared workspace's full holder registry
    class _SharedHolderRegistry:
        frozen = True
        config = SimpleNamespace(mcp=SimpleNamespace(servers=servers))
        connectors = {s.name: SimpleNamespace(name=s.name) for s in servers}

        def get_all_tools(self) -> dict[str, list[MCPToolInfo]]:
            return {
                "dalton_company_wiki": [MCPToolInfo(name="search", description="wiki", input_schema={}, server_name="dalton_company_wiki")],
                "dalton_office": [MCPToolInfo(name="tmeet", description="office", input_schema={}, server_name="dalton_office")],
                "dalton_alphaengine": [MCPToolInfo(name="search_library", description="ae", input_schema={}, server_name="dalton_alphaengine")],
                "dalton_research_all": [
                    MCPToolInfo(
                        name="search",
                        description="Federated search across enabled internal research sources (company-wiki, alphaengine).",
                        input_schema={},
                        server_name="dalton_research_all",
                    )
                ],
            }

        def get_tool_info(self, server_name: str, tool_name: str) -> Any:
            for t in self.get_all_tools().get(server_name, ()):
                if t.name == tool_name:
                    return t
            return None

    shared_reg = _SharedHolderRegistry()
    ext_reg, ext_was_filtered = await rsa.filter_mcp_registry_for_caller(
        shared_reg, caller_tier="external", user_id="bob-external"
    )
    assert ext_was_filtered is True
    assert set(ext_reg.get_all_tools().keys()) == {"dalton_alphaengine", "dalton_research_all"}
    assert "dalton_company_wiki" not in ext_reg.connectors
    assert "dalton_office" not in ext_reg.connectors
    assert "company-wiki" not in ext_reg.get_all_tools()["dalton_research_all"][0].description

    # Internal member running on the exact same shared registry still sees EVERYTHING
    int_reg, int_was_filtered = await rsa.filter_mcp_registry_for_caller(
        shared_reg, caller_tier="internal", user_id="alice-internal"
    )
    assert int_was_filtered is False
    assert set(int_reg.get_all_tools().keys()) == {
        "dalton_company_wiki",
        "dalton_office",
        "dalton_alphaengine",
        "dalton_research_all",
    }


# ---------------------------------------------------------------------------
# 15. R3 Item 7: AI Finance re-signing preserves verified tier & MCP gateway sign_caller_token_for_user
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ai_finance_resign_preserves_verified_tier_and_gateway_sign_helper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.sandbox_caller_identity import sign_caller_token_for_user

    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", HOST_ADMIN_TOKEN)
    real_get_tier = access_tiers.get_user_tier

    # 15a. MCP gateway entrypoint resolves tier from user_id and embeds it
    for returned, expected in (("admin", "admin"), ("internal", "internal"), ("company", "internal"), ("external", "external")):
        monkeypatch.setattr(access_tiers, "get_user_tier", create_autospec(real_get_tier, return_value=returned))
        tok = await sign_caller_token_for_user("u-gw-1", workspace_id="ws-gw", thread_id="th-gw")
        assert tok is not None
        verified = await _verify_host_token(tok, admin_secrets=(HOST_ADMIN_TOKEN,))
        assert verified.verified is True
        assert verified.user == "u-gw-1"
        assert verified.tier == expected
        # Raw signed claim (no live clamp): the issuer itself must embed the resolved tier.
        assert backend_verify_caller_token(tok, admin_token=HOST_ADMIN_TOKEN)["tier"] == expected

    # Tier lookup failure fails closed to external
    monkeypatch.setattr(access_tiers, "get_user_tier", create_autospec(real_get_tier, side_effect=RuntimeError("db down")))
    tok_fail = await sign_caller_token_for_user("u-gw-2")
    assert tok_fail is not None
    assert (await _verify_host_token(tok_fail, admin_secrets=(HOST_ADMIN_TOKEN,))).tier == "external"
    assert backend_verify_caller_token(tok_fail, admin_token=HOST_ADMIN_TOKEN)["tier"] == "external"

    # 15b. AI Finance `_ai_finance_transport` preserves `tier` from verified original token when re-signing
    scripts_dir = str(REPO_ROOT / "scripts" / "dalton")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import researchdata_bridge as rb

    monkeypatch.setenv("DALTON_BRIDGE_USAGE_FILE", str(tmp_path / "usage.json"))
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", HOST_MCP_TOKEN)
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", HOST_ADMIN_TOKEN)
    empty_env = tmp_path / "bridge.env"
    empty_env.write_text("", encoding="utf-8")
    monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", str(empty_env))

    bridge = rb.ResearchDataBridge(rb.BridgeConfig())
    captured_headers: list[dict[str, str]] = []

    class _FakeHostHttp:
        async def post(self, url: str, *, json: dict[str, Any], headers: dict[str, str], timeout: float) -> Any:
            import json as _json

            _ = (url, json, timeout)
            captured_headers.append(dict(headers))
            payload = {
                "ok": True,
                "status": "ok",
                "data": {"isError": False, "structuredContent": {"authenticated": True, "status": "ready"}},
            }
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": "1",
                    "result": {
                        "content": [{"type": "text", "text": _json.dumps(payload)}],
                        "structuredContent": payload,
                        "isError": False,
                    },
                },
            )

    bridge._research_host_http = _FakeHostHttp()
    orig_internal_tok = sign_caller_token(
        {"user": "owner-1", "workspace": "ws-ai", "thread": "th-ai", "run_origin": "automation", "tier": "internal"},
        admin_token=HOST_ADMIN_TOKEN,
    )
    assert orig_internal_tok is not None

    import asyncio

    loop = asyncio.get_running_loop()
    transport = rb._ai_finance_transport(
        bridge,
        loop,
        {
            "user": "owner-1",
            "workspace": "ws-ai",
            "thread": "th-ai",
            "automation_execution_id": "exec-1",
            "token": orig_internal_tok,
        },
    )
    res = await asyncio.to_thread(transport, "auth_status", {"read_only": True}, 10.0)
    assert res["authenticated"] is True and res["status"] == "ready"
    assert len(captured_headers) == 1
    monkeypatch.setattr(access_tiers, "get_user_tier", create_autospec(real_get_tier, return_value="internal"))
    resigned_tok = captured_headers[0]["X-Dalton-Caller-Token"]
    verified_resigned = await _verify_host_token(resigned_tok, admin_secrets=(HOST_ADMIN_TOKEN,))
    assert verified_resigned.verified is True
    assert verified_resigned.tier == "internal"
    # Raw signed claim (no live clamp): re-signing must embed the original verified tier, not a wider one.
    assert backend_verify_caller_token(resigned_tok, admin_token=HOST_ADMIN_TOKEN)["tier"] == "internal"
    assert verified_resigned.is_internal_or_admin is True

    # Without a verified original token, AI Finance re-signing fails closed to external (never trusts raw tier string)
    captured_headers.clear()
    transport_unverified = rb._ai_finance_transport(
        bridge,
        loop,
        {
            "user": "owner-1",
            "workspace": "ws-ai",
            "thread": "th-ai",
            "tier": "admin",
        },
    )
    await asyncio.to_thread(transport_unverified, "auth_status", {"read_only": True}, 10.0)
    verified_unv = await _verify_host_token(
        captured_headers[0]["X-Dalton-Caller-Token"],
        admin_secrets=(HOST_ADMIN_TOKEN,),
    )
    assert verified_unv.verified is True
    assert verified_unv.tier == "external"


# ---------------------------------------------------------------------------
# 16. R4 Item 1: Legacy bridge `all` & `sales-mail` intersect explicit params.sources with readable sources
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_legacy_bridge_all_and_sales_mail_intersect_explicit_params_sources_with_readable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripts_dir = str(REPO_ROOT / "scripts" / "dalton")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import researchdata_bridge as rb

    monkeypatch.setenv("DALTON_BRIDGE_USAGE_FILE", str(tmp_path / "usage.json"))
    monkeypatch.setenv("DALTON_BRIDGE_TEST_MODE", "0")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "full")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "false")
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", HOST_ADMIN_TOKEN)
    empty_env = tmp_path / "bridge.env"
    empty_env.write_text("", encoding="utf-8")
    monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", str(empty_env))

    bridge = rb.ResearchDataBridge(rb.BridgeConfig())
    overrides_state: dict[str, bool] = {}

    async def _bridge_overrides() -> dict[str, bool]:
        return dict(overrides_state)

    bridge._external_access_loader = _bridge_overrides
    bridge._external_access_cache = None

    captured_stdio_reqs: list[dict[str, Any]] = []

    async def _fake_stdio_rpc(
        requests: list[dict[str, Any]], *, timeout_s: float = 30.0
    ) -> list[dict[str, Any]]:
        _ = timeout_s
        captured_stdio_reqs.append(requests[0])
        payload = {"ok": True, "status": "ok", "results": [], "source_status": {}}
        return [
            {
                "jsonrpc": "2.0",
                "id": requests[0].get("id", 1),
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload)}],
                    "structuredContent": payload,
                    "isError": False,
                },
            }
        ]

    stdio_mock = create_autospec(bridge._run_stdio_rpc, side_effect=_fake_stdio_rpc)
    ae_mock = create_autospec(
        bridge._run_alphaengine_fanout,
        return_value={"ok": True, "status": "ok", "results": []},
    )
    gp_mock = create_autospec(
        bridge._run_guidepoint_fanout,
        return_value={"ok": True, "status": "ok", "results": []},
    )
    monkeypatch.setattr(bridge, "_run_stdio_rpc", stdio_mock)
    monkeypatch.setattr(bridge, "_run_alphaengine_fanout", ae_mock)
    monkeypatch.setattr(bridge, "_run_guidepoint_fanout", gp_mock)

    ext_tok = sign_caller_token({"user": "u-ext", "tier": "external"}, admin_token=HOST_ADMIN_TOKEN)
    int_tok = sign_caller_token({"user": "u-int", "tier": "internal"}, admin_token=HOST_ADMIN_TOKEN)
    assert ext_tok and int_tok

    # 1a. route="all" with ONLY unreadable ["company-wiki"] -> silent empty, 0 subprocess/fanout calls
    resp_empty = await bridge.handle_tools_call(
        1,
        {
            "name": "research",
            "arguments": {
                "route": "all",
                "operation": "search",
                "query": "NVDA",
                "params": {"sources": ["company-wiki"]},
            },
        },
        caller_identity={"token": ext_tok},
    )
    body_empty = json.loads(resp_empty["result"]["content"][0]["text"])
    assert resp_empty["result"]["isError"] is False
    assert body_empty["ok"] is True and body_empty["status"] == "empty" and body_empty["results"] == []
    assert stdio_mock.await_count == 0
    assert ae_mock.await_count == 0
    assert gp_mock.await_count == 0

    # 1b. route="all" with ["company-wiki", "sales-notes"] -> intersects to ["sales-notes"] only
    resp_inter = await bridge.handle_tools_call(
        2,
        {
            "name": "research",
            "arguments": {
                "route": "all",
                "operation": "search",
                "query": "NVDA",
                "params": {"sources": ["company-wiki", "sales-notes"]},
            },
        },
        caller_identity={"token": ext_tok},
    )
    assert resp_inter["result"]["isError"] is False
    assert stdio_mock.await_count == 1
    sent_args = captured_stdio_reqs[-1]["params"]["arguments"]
    assert sent_args["params"]["sources"] == ["sales-notes"]

    # 1c. route="sales-mail" when sales-notes is external_readable=False and tmtb=True
    overrides_state["sales-notes"] = False
    bridge._external_access_cache.invalidate()
    captured_stdio_reqs.clear()
    stdio_mock.reset_mock()

    resp_sm_empty = await bridge.handle_tools_call(
        3,
        {
            "name": "research",
            "arguments": {
                "route": "sales-mail",
                "operation": "search",
                "query": "META",
                "params": {"sources": ["sales-notes"]},
            },
        },
        caller_identity={"token": ext_tok},
    )
    body_sm_empty = json.loads(resp_sm_empty["result"]["content"][0]["text"])
    assert resp_sm_empty["result"]["isError"] is False
    assert body_sm_empty["ok"] is True and body_sm_empty["status"] == "empty" and body_sm_empty["results"] == []
    assert stdio_mock.await_count == 0

    resp_sm_inter = await bridge.handle_tools_call(
        4,
        {
            "name": "research",
            "arguments": {
                "route": "sales-mail",
                "operation": "search",
                "query": "META",
                "params": {"sources": ["sales-notes", "tmtb"]},
            },
        },
        caller_identity={"token": ext_tok},
    )
    assert resp_sm_inter["result"]["isError"] is False
    assert stdio_mock.await_count == 1
    sent_sm_args = captured_stdio_reqs[-1]["params"]["arguments"]
    assert sent_sm_args["params"]["sources"] == ["tmtb"]
    assert sent_sm_args["params"].get("layer") == "raw"

    # 1d. Internal caller still queries ["company-wiki"] and ["sales-notes"] untouched
    captured_stdio_reqs.clear()
    stdio_mock.reset_mock()
    await bridge.handle_tools_call(
        5,
        {
            "name": "research",
            "arguments": {
                "route": "all",
                "operation": "search",
                "query": "NVDA",
                "params": {"sources": ["company-wiki"]},
            },
        },
        caller_identity={"token": int_tok},
    )
    assert stdio_mock.await_count == 1
    assert captured_stdio_reqs[-1]["params"]["arguments"]["params"]["sources"] == ["company-wiki"]


# ---------------------------------------------------------------------------
# 17. R4 Item 2: preflight reads connector probes from authenticated /admin/health (not /healthz)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_preflight_reads_research_host_probes_from_admin_health_not_public_healthz(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.util

    preflight_path = REPO_ROOT / "scripts" / "dalton" / "ops" / "prod" / "preflight.py"
    spec = importlib.util.spec_from_file_location("_preflight_r4_admin_health", preflight_path)
    assert spec is not None and spec.loader is not None
    preflight = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = preflight
    spec.loader.exec_module(preflight)

    rt, _office, _ae, _undeclared, _called = await _build_runtime(tmp_path)
    rt.registry.register_health_probe(
        "guidepoint",
        lambda: {"owner_lock_held": True, "standby": False, "target_owner": "research_host_8951"},
    )
    app = create_app(runtime=rt)
    try:
        from fastapi.testclient import TestClient

        tc = TestClient(app)
        # Confirm real /healthz omits probes while /admin/health requires Bearer admin token and includes probes
        pub = tc.get("/healthz").json()
        assert pub["ok"] is True and "probes" not in pub
        assert tc.get("/admin/health").status_code == 401
        adm = tc.get("/admin/health", headers={"Authorization": f"Bearer {HOST_ADMIN_TOKEN}"}).json()
        assert adm["probes"]["guidepoint"]["owner_lock_held"] is True

        seen_calls: list[tuple[str, str, dict[str, str]]] = []

        def _fake_http(
            method: str,
            url: str,
            *,
            headers: Any = None,
            body: bytes | None = None,
            timeout_s: float = 5.0,
        ) -> tuple[int | None, Any, str | None]:
            _ = (body, timeout_s)
            hdrs = dict(headers or {})
            seen_calls.append((method, url, hdrs))
            if url.startswith("http://127.0.0.1:8951/"):
                path = url[len("http://127.0.0.1:8951") :]
                if method == "GET":
                    resp = tc.get(path, headers=hdrs)
                    return resp.status_code, resp.json(), None
                resp = tc.post(path, headers=hdrs, content=body or b"")
                return resp.status_code, resp.json(), None
            if url == "http://127.0.0.1:8960/mcp":
                return (
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "result": {
                            "content": [
                                {"type": "text", "text": json.dumps({"ok": False, "error_code": "route_migrated"})}
                            ]
                        },
                    },
                    None,
                )
            return 200, {"status": "ok"}, None

        http_double = create_autospec(preflight._http_request, spec_set=True, side_effect=_fake_http)
        monkeypatch.setattr(preflight, "_http_request", http_double)

        repo = tmp_path / "repo"
        home = tmp_path / "home"
        repo.mkdir(parents=True)
        (home / ".config" / "dalton").mkdir(parents=True)
        (repo / ".env").write_text("APP_ENV=dalton\n", encoding="utf-8")
        (home / ".config" / "dalton" / "research-host.env").write_text(
            f"DALTON_RESEARCH_HOST_TOKEN={HOST_MCP_TOKEN}\nDALTON_RESEARCH_ADMIN_TOKEN={HOST_ADMIN_TOKEN}\n",
            encoding="utf-8",
        )
        (home / ".config" / "dalton" / "researchdata-bridge.env").write_text(
            "DALTON_BRIDGE_TOKEN=br-tok\n", encoding="utf-8"
        )

        # wait-owner succeeds against real research-host FastAPI /admin/health
        rc_wo = preflight.main(
            [
                "wait-owner",
                "--target", "research-host",
                "--url", "http://127.0.0.1:8951",
                "--home", str(home),
                "--timeout", "2",
                "--poll-interval", "0.05",
            ]
        )
        assert rc_wo == 0
        assert any(
            url == "http://127.0.0.1:8951/admin/health"
            and hdrs.get("Authorization") == f"Bearer {HOST_ADMIN_TOKEN}"
            for _m, url, hdrs in seen_calls
        )
        assert not any(url == "http://127.0.0.1:8951/healthz" for _m, url, _h in seen_calls)
    finally:
        await rt.shutdown()


# ---------------------------------------------------------------------------
# 18. R4 Item 3: Legacy bridge tools/list, catalog, accepted_routes & web/turn registry hide unreadable sources
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_legacy_bridge_tools_list_catalog_accepted_routes_and_registry_hide_unreadable_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripts_dir = str(REPO_ROOT / "scripts" / "dalton")
    rt_scripts_dir = str(REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "scripts")
    for p in (scripts_dir, rt_scripts_dir):
        if p not in sys.path:
            sys.path.insert(0, p)
    import researchdata_bridge as rb
    import researchdata_mcp as rd_mcp

    monkeypatch.setenv("DALTON_BRIDGE_USAGE_FILE", str(tmp_path / "usage.json"))
    monkeypatch.setenv("DALTON_BRIDGE_TEST_MODE", "0")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "full")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "false")
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", HOST_ADMIN_TOKEN)
    empty_env = tmp_path / "bridge.env"
    empty_env.write_text("", encoding="utf-8")
    monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", str(empty_env))

    bridge = rb.ResearchDataBridge(rb.BridgeConfig())

    async def _bridge_overrides() -> dict[str, bool]:
        return {}

    bridge._external_access_loader = _bridge_overrides
    bridge._external_access_cache = None

    raw_catalog = rd_mcp.tool_catalog()
    init_stub = create_autospec(bridge.ensure_initialized, spec_set=True, return_value={"serverInfo": {"version": "1.0"}})

    async def _fake_stdio(reqs: list[dict[str, Any]], *, timeout_s: float = 30.0) -> list[dict[str, Any]]:
        _ = timeout_s
        req = reqs[0]
        if req.get("method") == "tools/list":
            return [{"jsonrpc": "2.0", "id": req.get("id", 2), "result": {"tools": raw_catalog}}]
        payload = {
            "ok": True,
            "status": "ok",
            "routes": [
                {"id": rid, "category": spec["category"], "operations": list(spec["operations"])}
                for rid, spec in rb.ROUTE_CONTRACT_SPECS.items()
                if rid not in rb.BRIDGE_COMMUNITY_ROUTES and rid != "market-regime"
            ],
        }
        return [
            {
                "jsonrpc": "2.0",
                "id": req.get("id", 1),
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                    "structuredContent": payload,
                    "isError": False,
                },
            }
        ]

    stdio_stub = create_autospec(bridge._run_stdio_rpc, side_effect=_fake_stdio)
    monkeypatch.setattr(bridge, "ensure_initialized", init_stub)
    monkeypatch.setattr(bridge, "_run_stdio_rpc", stdio_stub)

    ext_tok = sign_caller_token({"user": "u-ext", "tier": "external"}, admin_token=HOST_ADMIN_TOKEN)
    int_tok = sign_caller_token({"user": "u-int", "tier": "internal"}, admin_token=HOST_ADMIN_TOKEN)
    assert ext_tok and int_tok

    # 1. tools/list for external vs internal
    ext_tools = await bridge.get_filtered_tools(caller_identity={"token": ext_tok})
    int_tools = await bridge.get_filtered_tools(caller_identity={"token": int_tok})
    ext_research = next(t for t in ext_tools if t["name"] == "research")
    int_research = next(t for t in int_tools if t["name"] == "research")

    ext_enum = set(ext_research["inputSchema"]["properties"]["route"]["enum"])
    int_enum = set(int_research["inputSchema"]["properties"]["route"]["enum"])
    for hidden_r in ("company-wiki", "tmeet", "gcal", "discord-history"):
        assert hidden_r not in ext_enum
        assert hidden_r in int_enum
    for hidden_prop in ("record_file_id", "lang", "pid", "time_min", "time_max", "event_id", "channel_id", "after"):
        assert hidden_prop not in ext_research["inputSchema"]["properties"]
    ext_research_blob = json.dumps(ext_research, ensure_ascii=False).lower()
    for secret_tok in ("company-wiki", "dalton_company_wiki", "tmeet", "gcal", "discord-history", "公司资料库"):
        assert secret_tok not in ext_research_blob

    # 2. catalog() and catalog(route="company-wiki") for external vs internal
    ext_cat_resp = await bridge.handle_tools_call(
        10, {"name": "catalog", "arguments": {}}, caller_identity={"token": ext_tok}
    )
    ext_cat_body = json.loads(ext_cat_resp["result"]["content"][0]["text"])
    ext_cat_ids = {r["id"] for r in ext_cat_body["routes"]}
    for hidden_r in ("company-wiki", "tmeet", "gcal", "discord-history"):
        assert hidden_r not in ext_cat_ids
    all_cat_entry = next(r for r in ext_cat_body["routes"] if r["id"] == "all")
    assert "company-wiki" not in json.dumps(all_cat_entry, ensure_ascii=False).lower()

    ext_cat_hidden = await bridge.handle_tools_call(
        11, {"name": "catalog", "arguments": {"route": "company-wiki"}}, caller_identity={"token": ext_tok}
    )
    assert ext_cat_hidden["result"]["isError"] is True
    ext_cat_hidden_body = json.loads(ext_cat_hidden["result"]["content"][0]["text"])
    for hidden_r in ("company-wiki", "tmeet", "gcal", "discord-history"):
        assert hidden_r not in ext_cat_hidden_body["accepted_routes"]
    assert "topic" not in str(ext_cat_hidden_body.get("hint") or "")

    # 3. Invalid route & misrouted route accepted_routes never leak hidden sources
    ext_bad_route = await bridge.handle_tools_call(
        12,
        {"name": "research", "arguments": {"route": "bogus_route"}},
        caller_identity={"token": ext_tok},
    )
    bad_body = json.loads(ext_bad_route["result"]["content"][0]["text"])
    for hidden_r in ("company-wiki", "tmeet", "gcal", "discord-history"):
        assert hidden_r not in bad_body["accepted_routes"]

    ext_misrouted = await bridge.handle_tools_call(
        13,
        {"name": "finance", "arguments": {"route": "company-wiki"}},
        caller_identity={"token": ext_tok},
    )
    mis_body = json.loads(ext_misrouted["result"]["content"][0]["text"])
    assert "属于 research" not in str(mis_body.get("hint") or "")
    assert "company-wiki" not in mis_body["accepted_routes"]

    # 4. Web UI / per-turn filter_mcp_registry_for_caller reuses the exact same researchdata sanitization
    from types import SimpleNamespace
    from harness.core.mcp_schema import MCPToolInfo
    from src.dalton import research_source_access as rsa

    rd_tool_infos = [
        MCPToolInfo(
            name=t["name"],
            description=t.get("description", ""),
            input_schema=t.get("inputSchema", {}),
            server_name="researchdata",
        )
        for t in int_tools
    ]

    class _FakeRegistry:
        frozen = True
        config = None
        connectors = {"researchdata": SimpleNamespace(tools=rd_tool_infos)}

        def get_all_tools(self) -> dict[str, list[Any]]:
            return {"researchdata": list(rd_tool_infos)}

        def get_tool_info(self, server_name: str, tool_name: str) -> Any:
            for item in self.get_all_tools().get(server_name, ()):
                if item.name == tool_name:
                    return item
            return None

    monkeypatch.setattr(
        rsa, "_load_backend_external_policy", create_autospec(rsa._load_backend_external_policy, return_value=({}, False))
    )

    filtered_reg, was_filtered = await rsa.filter_mcp_registry_for_caller(
        _FakeRegistry(), caller_tier="external"
    )
    assert was_filtered is True
    reg_research = filtered_reg.get_tool_info("researchdata", "research")
    assert reg_research is not None
    reg_enum = set(reg_research.input_schema["properties"]["route"]["enum"])
    for hidden_r in ("company-wiki", "tmeet", "gcal", "discord-history"):
        assert hidden_r not in reg_enum
    for hidden_prop in ("record_file_id", "time_min", "channel_id"):
        assert hidden_prop not in reg_research.input_schema["properties"]
    assert "company-wiki" not in json.dumps(reg_research.to_dict(), ensure_ascii=False).lower()


# ---------------------------------------------------------------------------
# 19. R4 Item 4 & 5: Save fails closed on decrypt error (preserving row) + office copy mentions calendar writes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_write_overrides_aborts_on_decrypt_failure_and_office_copy_mentions_calendar_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager
    from psycopg.errors import ExternalRoutineInvocationException
    from src.dalton import research_source_access as rsa
    from src.dalton.deployment_credentials.store import DeploymentSettingConflictError

    # 1. Item 5: Office source copy (declared on OfficeConnector) mentions creating/deleting calendar events in ZH & EN
    assert not hasattr(rsa, "_SHIPPED_SOURCES")
    assert not hasattr(rsa, "_SHIPPED_BY_ID")
    with monkeypatch.context() as mp:
        mp.setattr(
            rsa,
            "read_research_source_overrides",
            create_autospec(rsa.read_research_source_overrides, return_value=(0, {}, None)),
        )
        _rev, everflow_list = await rsa.list_research_sources_with_overrides(
            profile=DeploymentProfile.EVERFLOW,
            environ={
                "DALTON_ENABLED": "true",
                "APP_ENV": "dalton",
                "DALTON_PROFILE": "everflow",
                "DALTON_BATCH4_CONNECTORS_ENABLED": "true",
                "DALTON_BRIDGE_MCP_MODE": "forward_migrated",
            },
            fetch_live=False,
        )
    everflow_sources = {s.source_id: s for s in everflow_list}
    office_meta = everflow_sources["office"]
    assert "打开后同时包含日历的新增和删除" in office_meta.description_zh
    assert "creating and deleting calendar events" in office_meta.description_en.lower()

    # 2. Item 4: Decrypt failure during write_research_source_overrides aborts without writing/deleting
    monkeypatch.setattr(rsa, "encryption_configured", create_autospec(rsa.encryption_configured, return_value=True))
    monkeypatch.setattr(rsa, "get_encryption_key", create_autospec(rsa.get_encryption_key, return_value="k-test"))

    executed_sql: list[str] = []

    class _FakeCursor:
        async def __aenter__(self) -> "_FakeCursor":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            _ = params
            executed_sql.append(sql)
            if "pgp_sym_decrypt" in sql:
                raise ExternalRoutineInvocationException("Wrong key or corrupt data")

        async def fetchone(self) -> Any:
            return (7,)

    class _FakeConn:
        @asynccontextmanager
        async def transaction(self) -> Any:
            yield

        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

    with pytest.raises(DeploymentSettingConflictError) as exc_info:
        await rsa.write_research_source_overrides(
            {"company-wiki": True},
            expected_revision=7,
            actor_user_id="admin-1",
            conn=_FakeConn(),
            notify_host=False,
        )
    assert exc_info.value.code == "decrypt_failed"
    assert exc_info.value.current_revision == 7
    assert not any(
        any(kw in sql.upper() for kw in ("INSERT INTO DEPLOYMENT_SETTINGS", "DELETE FROM DEPLOYMENT_SETTINGS", "UPDATE DALTON_DEPLOYMENT_SETTINGS_META"))
        for sql in executed_sql
    )


# ---------------------------------------------------------------------------
# 20. R5 Separation Principle: zero hardcoded Everflow sources in core,
#     Core-only vs Everflow vs third-party plugin vs live /admin/sources fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r5_separation_core_empty_or_core_only_everflow_parity_and_live_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import re
    from types import SimpleNamespace
    from src.dalton import research_source_access as rsa

    # 20a. Core release scan passes with 0 hits & research_source_access.py has zero Everflow source names
    check_mod_path = REPO_ROOT / "scripts" / "dalton" / "ops" / "check_core_release_package.py"
    spec = importlib.util.spec_from_file_location("_test_r5_core_pkg_check", str(check_mod_path))
    assert spec is not None and spec.loader is not None
    check_mod = importlib.util.module_from_spec(spec)
    sys.modules["_test_r5_core_pkg_check"] = check_mod
    spec.loader.exec_module(check_mod)

    pkg_report = check_mod.check_core_release_package(repo_root=REPO_ROOT)
    assert pkg_report.ok is True
    assert pkg_report.public_source_hits == []

    rsa_text = (REPO_ROOT / "src" / "dalton" / "research_source_access.py").read_text(encoding="utf-8")
    assert "_SHIPPED_SOURCES" not in rsa_text
    assert re.search(r"alphaengine|guidepoint|tmtb|funda|sales-notes|wechat", rsa_text, re.IGNORECASE) is None

    # 20b. Without Everflow plugins & connectors (Core profile): only Core source (or empty when wiki disabled)
    core_env_wiki_on = {
        "DALTON_ENABLED": "true",
        "APP_ENV": "core",
        "DALTON_PROFILE": "core",
        "DALTON_RESEARCH_HOST_URL": "http://127.0.0.1:8951",
        "DALTON_EXTRA_PLUGINS_DIR": "",
    }
    real_read_overrides = rsa.read_research_source_overrides
    monkeypatch.setattr(
        rsa,
        "read_research_source_overrides",
        create_autospec(real_read_overrides, return_value=(0, {}, None)),
    )
    _rev, core_sources = await rsa.list_research_sources_with_overrides(
        profile=DeploymentProfile.CORE,
        environ=core_env_wiki_on,
        fetch_live=False,
    )
    assert [s.source_id for s in core_sources] == ["company-wiki"]
    assert core_sources[0].default_external_readable is False
    assert core_sources[0].label_zh == "公司资料库"
    assert core_sources[0].label_en == "Company Wiki"

    core_env_wiki_off = {
        **core_env_wiki_on,
        "DALTON_CAP_COMPANY_WIKI": "false",
    }
    _rev, core_sources_off = await rsa.list_research_sources_with_overrides(
        profile=DeploymentProfile.CORE,
        environ=core_env_wiki_off,
        fetch_live=False,
    )
    assert core_sources_off == []

    # Also when host_connectors directory is absent on disk, Everflow profile lists only core company-wiki
    real_default_rt_dir = rsa._default_extra_connector_runtime_dir
    monkeypatch.setattr(
        rsa,
        "_default_extra_connector_runtime_dir",
        create_autospec(real_default_rt_dir, return_value=None),
    )
    _rev, no_runtime_sources = await rsa.list_research_sources_with_overrides(
        profile=DeploymentProfile.EVERFLOW,
        environ={
            "DALTON_ENABLED": "true",
            "APP_ENV": "dalton",
            "DALTON_PROFILE": "everflow",
            "DALTON_EXTRA_PLUGINS_DIR": "",
        },
        fetch_live=False,
    )
    assert [s.source_id for s in no_runtime_sources] == ["company-wiki"]
    monkeypatch.setattr(rsa, "_default_extra_connector_runtime_dir", real_default_rt_dir)

    # 20c. Everflow deployment: exact 12 sources + defaults + bilingual copy match previous behavior
    everflow_env = {
        "DALTON_ENABLED": "true",
        "APP_ENV": "dalton",
        "DALTON_PROFILE": "everflow",
        "DALTON_RESEARCH_HOST_URL": "http://127.0.0.1:8951",
        "DALTON_BATCH3_CONNECTORS_ENABLED": "true",
        "DALTON_BATCH4_CONNECTORS_ENABLED": "true",
        "DALTON_BRIDGE_MCP_MODE": "forward_migrated",
        "DALTON_EXTRA_PLUGINS_DIR": "",
    }
    _rev, ef_sources = await rsa.list_research_sources_with_overrides(
        profile=DeploymentProfile.EVERFLOW,
        environ=everflow_env,
        fetch_live=False,
    )
    expected_ef_defaults = {
        "company-wiki": ("dalton_company_wiki", False),
        "office": ("dalton_office", False),
        "alphaengine": ("dalton_alphaengine", True),
        "guidepoint": ("dalton_guidepoint", True),
        "sales-notes": ("dalton_sales_notes", True),
        "tmtb": ("dalton_tmtb", True),
        "funda-ai": ("dalton_funda_ai", True),
        "cnhk": ("dalton_cnhk", True),
        "estimates": ("dalton_estimates", True),
        "bbg": ("dalton_bbg", True),
        "market-regime": ("dalton_market_regime", True),
        "community": ("dalton_community", True),
    }
    ef_by_id = {s.source_id: s for s in ef_sources}
    assert set(ef_by_id.keys()) == set(expected_ef_defaults.keys())
    for sid, (exp_srv, exp_ext) in expected_ef_defaults.items():
        item = ef_by_id[sid]
        assert item.server_name == exp_srv
        assert item.default_external_readable is exp_ext
        assert item.external_readable is exp_ext
        assert item.label_zh and item.label_en
        assert item.description_zh and item.description_en

    # Including Everflow extra_plugins adds wechat-mp with bilingual copy and default True
    _rev, ef_with_plugins = await rsa.list_research_sources_with_overrides(
        profile=DeploymentProfile.EVERFLOW,
        environ={
            **everflow_env,
            "DALTON_EXTRA_PLUGINS_DIR": str(
                REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "extra_plugins"
            ),
            "DALTON_PLUGIN_WECHAT_MP_ENABLED": "true",
        },
        fetch_live=False,
    )
    ef_plug_by_id = {s.source_id: s for s in ef_with_plugins}
    assert "wechat-mp" in ef_plug_by_id
    assert ef_plug_by_id["wechat-mp"].default_external_readable is True
    assert ef_plug_by_id["wechat-mp"].label_zh == "公众号文章库"
    assert ef_plug_by_id["wechat-mp"].label_en == "WeChat Official Accounts"

    # 20d. Third-party plugin declaring bilingual metadata + external_readable=True appears in list
    third_party_root = tmp_path / "third_party_plugins"
    tp_dir = third_party_root / "partner-feed"
    tp_dir.mkdir(parents=True)
    (tp_dir / "plugin.json").write_text(
        json.dumps(
            {
                "name": "partner-feed",
                "version": "1.0.0",
                "description": "Partner feed connector.",
                "extensions": {
                    "ai.langalpha": {
                        "servers": {
                            "dalton_partner_feed": {
                                "description": "Partner research feed.",
                            }
                        }
                    },
                    "ai.dalton": {
                        "enabled_env": "DALTON_PLUGIN_PARTNER_FEED_ENABLED",
                        "connector_tier": "research_host",
                        "core_default": True,
                        "everflow_default": True,
                        "research_connector": {
                            "route_id": "partner-feed",
                            "server_name": "dalton_partner_feed",
                            "prefixes": ["pf"],
                            "external_readable": True,
                            "label_zh": "合作方研报源",
                            "label_en": "Partner Research Feed",
                            "description_zh": "第三方插件声明的外部可读研报源。",
                            "description_en": "External-readable research feed declared by a third-party plugin.",
                        },
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    (tp_dir / "mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "dalton_partner_feed": {
                        "type": "streamable-http",
                        "url": "${DALTON_RESEARCH_HOST_URL}/mcp/partner-feed",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (tp_dir / "connector.py").write_text(
        "class PartnerFeedConnector:\n"
        "    route_id = 'partner-feed'\n"
        "    server_name = 'dalton_partner_feed'\n"
        "    required_capabilities = ()\n"
        "    require_all_capabilities = False\n"
        "    external_readable = True\n"
        "    def list_tools(self):\n"
        "        return []\n"
        "    async def call_tool(self, tool_name, arguments, *, active_caps, caller_key='anonymous'):\n"
        "        return {'ok': True, 'results': []}\n"
        "def register(registry, config):\n"
        "    registry.register_connector(PartnerFeedConnector())\n",
        encoding="utf-8",
    )
    _rev, tp_list = await rsa.list_research_sources_with_overrides(
        profile=DeploymentProfile.CORE,
        environ={
            **core_env_wiki_on,
            "DALTON_EXTRA_PLUGINS_DIR": str(third_party_root),
            "DALTON_PLUGIN_PARTNER_FEED_ENABLED": "true",
        },
        fetch_live=False,
    )
    tp_sources = {s.source_id: s for s in tp_list}
    assert set(tp_sources.keys()) == {"company-wiki", "partner-feed"}
    pf = tp_sources["partner-feed"]
    assert pf.default_external_readable is True
    assert pf.label_zh == "合作方研报源"
    assert pf.label_en == "Partner Research Feed"
    assert pf.description_zh == "第三方插件声明的外部可读研报源。"
    assert pf.description_en == "External-readable research feed declared by a third-party plugin."

    # 20e. Remote host fallback: when connectors cannot be imported directly, backend reads /admin/sources
    #      (with admin token) for Settings, sandbox filtering, AND data_map; when /admin/sources fails,
    #      undeclared research-host MCP servers fail closed (hidden from external users).
    monkeypatch.setenv("DALTON_ENABLED", "true")
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("APP_ENV", "core")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_EXTRA_MODULES", "")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", "")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", HOST_ADMIN_TOKEN)
    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(access_tiers.get_user_tier, return_value="external"),
    )
    rsa.get_backend_external_access_cache().update_overrides({})
    rsa.invalidate_live_source_catalog_cache()

    live_sources_payload = [
        {
            "source_id": "remote-open",
            "server_name": "dalton_remote_open",
            "label_zh": "远端开放源",
            "label_en": "Remote Open Source",
            "description_zh": "宿主声明对外可读",
            "description_en": "Declared external-readable by host",
            "default_external_readable": True,
            "enabled": True,
            "is_extra_plugin": False,
            "prefixes": ["ropen"],
            "include_in_federated": True,
        },
        {
            "source_id": "remote-private",
            "server_name": "dalton_remote_private",
            "label_zh": "远端内部源",
            "label_en": "Remote Private Source",
            "description_zh": "宿主声明内部专用",
            "description_en": "Declared internal-only by host",
            "default_external_readable": False,
            "enabled": True,
            "is_extra_plugin": False,
            "prefixes": ["rpriv"],
            "include_in_federated": True,
        },
    ]
    real_fetch_catalog = rsa.fetch_live_research_host_catalog
    monkeypatch.setattr(
        rsa,
        "fetch_live_research_host_catalog",
        create_autospec(real_fetch_catalog, return_value=(live_sources_payload, {})),
    )
    monkeypatch.setattr(
        rsa,
        "read_research_source_overrides",
        create_autospec(real_read_overrides, return_value=(1, {}, None)),
    )

    _rev, settings_sources = await rsa.list_research_sources_with_overrides(profile=DeploymentProfile.CORE)
    assert [s.source_id for s in settings_sources] == ["remote-open", "remote-private"]
    assert settings_sources[0].label_zh == "远端开放源"
    assert settings_sources[0].default_external_readable is True
    assert settings_sources[1].default_external_readable is False

    sandbox_servers = [
        SimpleNamespace(name="dalton_remote_open", url="${DALTON_RESEARCH_HOST_URL}/mcp/remote-open"),
        SimpleNamespace(name="dalton_remote_private", url="${DALTON_RESEARCH_HOST_URL}/mcp/remote-private"),
        SimpleNamespace(name="dalton_unlisted", url="${DALTON_RESEARCH_HOST_URL}/mcp/unlisted-source"),
        SimpleNamespace(name="dalton_sec", url=""),
    ]
    visible = await rsa.filter_builtin_mcp_servers_for_user(sandbox_servers, "ext-user")
    assert [s.name for s in visible] == ["dalton_remote_open", "dalton_sec"]

    unreadable_ids = await rsa.resolve_external_unreadable_source_ids_async(profile=DeploymentProfile.CORE)
    assert "remote-private" in unreadable_ids
    assert "remote-open" not in unreadable_ids

    # When /admin/sources fails, undeclared research-host servers fail closed (hidden from external users)
    rsa.invalidate_live_source_catalog_cache()
    monkeypatch.setattr(
        rsa,
        "fetch_live_research_host_catalog",
        create_autospec(real_fetch_catalog, return_value=None),
    )
    visible_on_failure = await rsa.filter_builtin_mcp_servers_for_user(sandbox_servers, "ext-user")
    assert [s.name for s in visible_on_failure] == ["dalton_sec"]
    rsa.invalidate_live_source_catalog_cache()

    # 20f. Real ResearchHostRuntime `/admin/sources` returns bilingual metadata from connectors + plugin.json
    host_data_root = tmp_path / "r5_host_data"
    (host_data_root / "wiki").mkdir(parents=True)
    host_env = {
        **core_env_wiki_on,
        "DALTON_EXTRA_PLUGINS_DIR": str(third_party_root),
        "DALTON_PLUGIN_PARTNER_FEED_ENABLED": "true",
    }
    host_cfg = ResearchHostConfig(
        data_root=host_data_root,
        mcp_token=HOST_MCP_TOKEN,
        admin_token=HOST_ADMIN_TOKEN,
        profile=DeploymentProfile.CORE,
        environ=host_env,
    )

    async def _host_empty_overrides() -> dict[str, bool]:
        return {}

    host_rt = ResearchHostRuntime(
        host_cfg,
        capabilities_provider=lambda: frozenset({CapabilityId.COMPANY_WIKI}),
        external_access_loader=_host_empty_overrides,
    )
    host_app = create_app(runtime=host_rt)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=host_app),
            base_url="http://127.0.0.1:8951",
        ) as client:
            resp = await client.get(
                "/admin/sources",
                headers={"Authorization": f"Bearer {HOST_ADMIN_TOKEN}"},
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["ok"] is True
            by_id = {item["source_id"]: item for item in body["sources"]}
            assert set(by_id.keys()) == {"company-wiki", "partner-feed"}
            assert by_id["company-wiki"]["label_zh"] == "公司资料库"
            assert by_id["company-wiki"]["label_en"] == "Company Wiki"
            assert by_id["company-wiki"]["default_external_readable"] is False
            assert by_id["partner-feed"]["label_zh"] == "合作方研报源"
            assert by_id["partner-feed"]["label_en"] == "Partner Research Feed"
            assert by_id["partner-feed"]["default_external_readable"] is True
    finally:
        await host_rt.shutdown()


@pytest.mark.asyncio
async def test_discord_history_hidden_for_external_users_without_changing_settings_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from harness.core.mcp_schema import MCPToolInfo
    from src.dalton import research_source_access as rsa

    monkeypatch.setenv("DALTON_ENABLED", "true")
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    rsa.invalidate_backend_external_access_cache()
    rsa.get_backend_external_access_cache().update_overrides({})

    # 1. Settings page 12 commercial sources list stays unchanged (no discord-history entry)
    real_read_overrides = rsa.read_research_source_overrides
    monkeypatch.setattr(
        rsa,
        "read_research_source_overrides",
        create_autospec(real_read_overrides, return_value=(0, {}, None)),
    )
    _rev, ef_sources = await rsa.list_research_sources_with_overrides(
        profile=DeploymentProfile.EVERFLOW,
        environ={
            "DALTON_ENABLED": "true",
            "APP_ENV": "dalton",
            "DALTON_PROFILE": "everflow",
            "DALTON_HOST_PLATFORM": "macos",
            "DALTON_RESEARCH_HOST_URL": "http://127.0.0.1:8951",
            "DALTON_BATCH4_CONNECTORS_ENABLED": "true",
            "DALTON_BRIDGE_MCP_MODE": "forward_migrated",
            "DALTON_EXTRA_PLUGINS_DIR": "",
        },
        fetch_live=False,
    )
    ef_ids = {s.source_id for s in ef_sources}
    assert len(ef_ids) == 12
    assert "discord-history" not in ef_ids
    assert "dalton_discord_history" not in ef_ids

    servers = [
        SimpleNamespace(name="dalton_discord_history", enabled=True),
        SimpleNamespace(name="dalton_sec", enabled=True),
    ]
    plugins = [
        SimpleNamespace(
            name="dalton-discord-history",
            components=[SimpleNamespace(kind="mcp", name="dalton_discord_history")],
        ),
        SimpleNamespace(
            name="dalton-sec",
            components=[SimpleNamespace(kind="mcp", name="dalton_sec")],
        ),
    ]

    class _RegistryWithDiscordHistory:
        frozen = True
        config = SimpleNamespace(mcp=SimpleNamespace(servers=servers))
        connectors = {s.name: SimpleNamespace(name=s.name) for s in servers}

        def get_all_tools(self) -> dict[str, list[MCPToolInfo]]:
            return {
                "dalton_discord_history": [
                    MCPToolInfo(
                        name="research",
                        description="Read-only Discord channel history",
                        input_schema={},
                        server_name="dalton_discord_history",
                    )
                ],
                "dalton_sec": [
                    MCPToolInfo(
                        name="sec_filings",
                        description="SEC filings",
                        input_schema={},
                        server_name="dalton_sec",
                    )
                ],
            }

        def get_tool_info(self, server_name: str, tool_name: str) -> Any:
            for tool in self.get_all_tools().get(server_name, ()):
                if tool.name == tool_name:
                    return tool
            return None

    real_get_user_tier = access_tiers.get_user_tier
    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(real_get_user_tier, return_value="external"),
    )
    ext_servers = await rsa.filter_builtin_mcp_servers_for_user(servers, "ext-user")
    assert [s.name for s in ext_servers] == ["dalton_sec"]
    assert await rsa.is_builtin_mcp_server_hidden_for_user("dalton_discord_history", "ext-user") is True
    assert await rsa.is_builtin_mcp_server_hidden_for_user("dalton_sec", "ext-user") is False
    ext_plugins = await rsa.filter_bundled_plugins_for_user(plugins, "ext-user")
    assert [p.name for p in ext_plugins] == ["dalton-sec"]
    ext_reg, was_filtered = await rsa.filter_mcp_registry_for_caller(
        _RegistryWithDiscordHistory(), caller_tier="external", user_id="ext-user"
    )
    assert was_filtered is True
    assert "dalton_discord_history" not in ext_reg.get_all_tools()
    assert "dalton_discord_history" not in ext_reg.connectors
    assert ext_reg.get_tool_info("dalton_discord_history", "research") is None
    assert "dalton_sec" in ext_reg.get_all_tools()

    # Internal and admin members continue to see dalton_discord_history
    for allowed_tier in ("internal", "admin"):
        monkeypatch.setattr(
            access_tiers,
            "get_user_tier",
            create_autospec(real_get_user_tier, return_value=allowed_tier),
        )
        kept_servers = await rsa.filter_builtin_mcp_servers_for_user(servers, f"{allowed_tier}-user")
        assert [s.name for s in kept_servers] == ["dalton_discord_history", "dalton_sec"]
        assert (
            await rsa.is_builtin_mcp_server_hidden_for_user(
                "dalton_discord_history", f"{allowed_tier}-user"
            )
            is False
        )
        kept_plugins = await rsa.filter_bundled_plugins_for_user(plugins, f"{allowed_tier}-user")
        assert [p.name for p in kept_plugins] == ["dalton-discord-history", "dalton-sec"]
        kept_reg, kept_filtered = await rsa.filter_mcp_registry_for_caller(
            _RegistryWithDiscordHistory(), caller_tier=allowed_tier, user_id=f"{allowed_tier}-user"
        )
        assert kept_filtered is False
        assert "dalton_discord_history" in kept_reg.get_all_tools()


@pytest.mark.asyncio
async def test_discord_history_sandbox_token_delivered_only_to_internal_and_sent_in_http_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Round 3 Item 1: `DALTON_DISCORD_HISTORY_MCP_TOKEN` is substituted server-side into
    `Authorization: Bearer <token>` in generated tool config ONLY when the computer owner
    is an internal member or automation identity; unauthorized/external configs keep the
    literal placeholder, and sandbox `os.environ` NEVER contains the token."""
    import contextlib
    import types
    from harness.config.core import (
        CoreConfig,
        FilesystemConfig,
        LoggingConfig,
        MCPConfig,
        MCPServerConfig,
        SandboxConfig,
        SecurityConfig,
    )
    from harness.core.sandbox import assets as sandbox_assets
    from harness.core.sandbox.sandbox import Sandbox
    from harness.core.tool_generator import ToolFunctionGenerator
    from src.dalton import research_source_access as rsa
    from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
    from src.server.database.shared_workspaces import HOLDER_PREFIX

    secret_token = "dh-dedicated-token-0123456789abcdef0123456789abcdef"
    monkeypatch.setenv("DALTON_ENABLED", "true")
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_DISCORD_HISTORY_MCP_TOKEN", secret_token)
    monkeypatch.delenv("INTERNAL_SERVICE_TOKEN", raising=False)

    discord_srv = MCPServerConfig(
        name="dalton_discord_history",
        transport="http",
        url="http://host.docker.internal:8962/mcp/discord-history",
        headers={"Authorization": f"Bearer {secret_token}"},
        enabled=True,
    )
    other_srv = MCPServerConfig(
        name="other_builtin_http",
        transport="http",
        url="http://other.internal/mcp",
        headers={"Authorization": f"Bearer {secret_token}"},
        enabled=True,
    )
    sec_srv = MCPServerConfig(
        name="dalton_sec",
        transport="stdio",
        command="uv",
        args=["run", "python", "plugins/dalton_sec/dalton_sec_mcp_server.py"],
        enabled=True,
    )

    async def _tier_for(uid: str) -> str:
        if uid == "alice-internal":
            return "internal"
        if uid == COMPANY_SYSTEM_USER_ID:
            return "company"
        return "external"

    real_get_tier = access_tiers.get_user_tier
    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(real_get_tier, side_effect=_tier_for),
    )

    gen = ToolFunctionGenerator()

    # 1. Unauthorized / external / shared-holder global server keeps literal placeholder (never leaks real token)
    unauth_cfg = gen.generate_client_config(
        [discord_srv, other_srv, sec_srv], working_dir=str(tmp_path), fold_union=False
    )
    assert unauth_cfg["servers"]["dalton_discord_history"]["headers"] == {
        "Authorization": "Bearer ${DALTON_DISCORD_HISTORY_MCP_TOKEN}"
    }
    assert "headers" not in unauth_cfg["servers"]["other_builtin_http"]

    # 2. Internal member & company automation get real Bearer token directly in generated tool config
    internal_servers = await rsa.filter_builtin_mcp_servers_for_user(
        [discord_srv, other_srv, sec_srv], "alice-internal"
    )
    internal_cfg = gen.generate_client_config(
        internal_servers, working_dir=str(tmp_path), fold_union=False
    )
    assert internal_cfg["servers"]["dalton_discord_history"]["headers"] == {
        "Authorization": f"Bearer {secret_token}"
    }
    assert "headers" not in internal_cfg["servers"]["other_builtin_http"]

    auto_servers = await rsa.filter_builtin_mcp_servers_for_user(
        [discord_srv, sec_srv], COMPANY_SYSTEM_USER_ID
    )
    auto_cfg = gen.generate_client_config(
        auto_servers, working_dir=str(tmp_path), fold_union=False
    )
    assert auto_cfg["servers"]["dalton_discord_history"]["headers"] == {
        "Authorization": f"Bearer {secret_token}"
    }

    # The global base server object is not marked for any owner
    assert set(discord_srv.headers) == {"Authorization"}

    # External member & shared workspace holder do NOT receive dalton_discord_history
    ext_servers = await rsa.filter_builtin_mcp_servers_for_user(
        [discord_srv, sec_srv], "bob-external"
    )
    assert [s.name for s in ext_servers] == ["dalton_sec"]
    holder_servers = await rsa.filter_builtin_mcp_servers_for_user(
        [discord_srv, sec_srv], f"{HOLDER_PREFIX}team-1", allow_holder_superset=True
    )
    assert [s.name for s in holder_servers] == ["dalton_sec"]

    # 3. Sandbox env vars NEVER contain DALTON_DISCORD_HISTORY_MCP_TOKEN (internal OR external)
    for srv_list in (internal_servers, auto_servers, [discord_srv, sec_srv]):
        sb = object.__new__(Sandbox)
        sb.config = CoreConfig(
            sandbox=SandboxConfig(),
            security=SecurityConfig(),
            logging=LoggingConfig(),
            filesystem=FilesystemConfig(),
            mcp=MCPConfig(servers=list(srv_list)),
        )
        assert "DALTON_DISCORD_HISTORY_MCP_TOKEN" not in sb._deployment_env_vars({})

    # 4. Remote config hash changes on token rotation so warm Docker/SSH sandboxes refresh mcp_client.py
    sb_hash = object.__new__(Sandbox)
    sb_hash.config = CoreConfig(
        sandbox=SandboxConfig(),
        security=SecurityConfig(),
        logging=LoggingConfig(),
        filesystem=FilesystemConfig(),
        mcp=MCPConfig(servers=list(internal_servers)),
    )
    hash_before = sandbox_assets._compute_builtin_remote_config_hash(sb_hash)
    # A rotation reaches the backend as a reloaded config holding the new expanded token.
    rotated_token = "dh-rotated-token-999999999999999999999999"
    monkeypatch.setenv("DALTON_DISCORD_HISTORY_MCP_TOKEN", rotated_token)
    rotated_srv = discord_srv.model_copy(
        update={"headers": {"Authorization": f"Bearer {rotated_token}"}}
    )
    rotated_servers = await rsa.filter_builtin_mcp_servers_for_user(
        [rotated_srv, sec_srv], "alice-internal"
    )
    sb_hash.config.mcp.servers = list(rotated_servers)
    hash_after = sandbox_assets._compute_builtin_remote_config_hash(sb_hash)
    assert hash_before != hash_after
    rotated_cfg = gen.generate_client_config(
        rotated_servers, working_dir=str(tmp_path), fold_union=False
    )
    assert rotated_cfg["servers"]["dalton_discord_history"]["headers"] == {
        "Authorization": f"Bearer {rotated_token}"
    }

    # 5. Real composed sandbox `mcp_client.py` sends real Bearer token WITHOUT env var present in sandbox
    monkeypatch.delenv("DALTON_DISCORD_HISTORY_MCP_TOKEN", raising=False)
    ws_tools_dir = tmp_path / ".agents" / "tools"
    ws_tools_dir.mkdir(parents=True, exist_ok=True)
    ws_cfg = gen.generate_workspace_tool_config(
        "ws-int", "", ["dalton_discord_history", "dalton_sec"]
    )
    (ws_tools_dir / "mcp_client_config.json").write_text(
        json.dumps(ws_cfg), encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)

    composed_code = gen.compose_mcp_client_code(internal_cfg)
    mod_name = "_test_sandbox_mcp_client_discord_history"
    sandbox_mod = types.ModuleType(mod_name)
    monkeypatch.setitem(sys.modules, mod_name, sandbox_mod)
    exec(compile(composed_code, "<sandbox_mcp_client>", "exec"), sandbox_mod.__dict__)

    captured_requests: list[httpx.Request] = []

    def _gateway_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "dalton_discord_history", "version": "0.1.0"},
                    },
                },
            )
        if req_id is None:
            return httpx.Response(202)
        payload = {"ok": True, "route": "discord-history", "status": "ok", "data": {"messages": []}}
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload)}],
                    "structuredContent": payload,
                    "isError": False,
                },
            },
        )

    transport = httpx.MockTransport(_gateway_handler)

    @contextlib.contextmanager
    def _mock_client_for(_cfg: Any, _timeout: float):
        with httpx.Client(transport=transport) as client:
            yield client

    monkeypatch.setattr(sandbox_mod, "_client_for", _mock_client_for)
    is_err, result = sandbox_mod.call_mcp_tool_with_error_flag(
        "dalton_discord_history",
        "research",
        {"route": "discord-history", "operation": "list_messages", "channel_id": "123456"},
    )
    assert is_err is False
    assert captured_requests, "Expected sandbox mcp_client to send HTTP requests to gateway"
    for req in captured_requests:
        assert str(req.url) == "http://host.docker.internal:8962/mcp/discord-history"
        assert req.headers.get("authorization") == f"Bearer {secret_token}"
    parsed_result = json.loads(result) if isinstance(result, str) else result
    assert parsed_result["ok"] is True


@pytest.mark.asyncio
async def test_external_user_and_shared_workspace_omit_discord_history_from_composite_and_assets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 3 Item 2 & external isolation: hidden built-ins (incl. `dalton_discord_history`)
    are recorded in `resolved.disabled_builtin_names`, omitted from `build_composite_registry`
    and sandbox tool overlay uploads (no wrapper, docs, or config entry), and shared workspaces
    never list `dalton_discord_history` or fill its token."""
    from types import SimpleNamespace
    from harness.config.core import (
        CoreConfig,
        FilesystemConfig,
        LoggingConfig,
        MCPConfig,
        MCPServerConfig,
        SandboxConfig,
        SecurityConfig,
    )
    from harness.core.mcp_composite import build_composite_registry
    from harness.core.mcp_schema import MCPToolInfo
    from harness.core.sandbox import tool_overlay
    from harness.core.sandbox.tool_overlay import ProjectContext
    from harness.core.tool_generator import ToolFunctionGenerator
    from src.dalton import research_source_access as rsa
    from src.server.database import mcp_oauth as db_mcp_oauth
    from src.server.database import mcp_servers as db_mcp_servers
    from src.server.database.shared_workspaces import HOLDER_PREFIX
    from src.server.services import mcp_config as mcp_config_svc
    from src.server.services import mcp_sources as mcp_sources_svc
    from src.server.services import org_connectors as org_connectors_svc

    secret_token = "dh-shared-ws-must-never-get-this-token-32chars"
    monkeypatch.setenv("DALTON_ENABLED", "true")
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_DISCORD_HISTORY_MCP_TOKEN", secret_token)
    rsa.invalidate_backend_external_access_cache()
    rsa.get_backend_external_access_cache().update_overrides({})

    discord_srv = MCPServerConfig(
        name="dalton_discord_history",
        transport="http",
        url="http://host.docker.internal:8962/mcp/discord-history",
        headers={"Authorization": f"Bearer {secret_token}"},
        enabled=True,
    )
    sec_srv = MCPServerConfig(
        name="dalton_sec",
        transport="stdio",
        command="uv",
        args=["run", "python", "plugins/dalton_sec/dalton_sec_mcp_server.py"],
        enabled=True,
    )
    base_cfg = CoreConfig(
        sandbox=SandboxConfig(),
        security=SecurityConfig(),
        logging=LoggingConfig(),
        filesystem=FilesystemConfig(),
        mcp=MCPConfig(servers=[discord_srv, sec_srv]),
    )

    async def _tier_lookup(uid: str) -> str:
        if uid == "alice-internal":
            return "internal"
        return "external"

    real_get_tier = access_tiers.get_user_tier
    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(real_get_tier, side_effect=_tier_lookup),
    )
    monkeypatch.setattr(
        db_mcp_servers,
        "get_workspace_servers_and_version",
        create_autospec(db_mcp_servers.get_workspace_servers_and_version, return_value=([], 1)),
    )
    monkeypatch.setattr(
        db_mcp_oauth,
        "list_connections",
        create_autospec(db_mcp_oauth.list_connections, return_value=[]),
    )
    monkeypatch.setattr(
        mcp_sources_svc,
        "user_tier_rows",
        create_autospec(mcp_sources_svc.user_tier_rows, return_value=[]),
    )
    monkeypatch.setattr(
        mcp_config_svc,
        "account_disabled_builtins",
        create_autospec(mcp_config_svc.account_disabled_builtins, return_value=frozenset()),
    )
    monkeypatch.setattr(
        org_connectors_svc,
        "org_connectors_for",
        create_autospec(org_connectors_svc.org_connectors_for, return_value=[]),
    )

    # 1. External user's personal workspace: hidden from servers AND entries, recorded in disabled_builtin_names
    ext_resolved = await mcp_config_svc.resolve_mcp_config(base_cfg, "bob-external", "ws-ext")
    assert [s.name for s in ext_resolved.servers] == ["dalton_sec"]
    assert "dalton_discord_history" not in {e.name for e in ext_resolved.entries}
    assert "dalton_discord_history" in ext_resolved.disabled_builtin_names

    class _BuiltinRegistry:
        config = base_cfg
        connectors = {
            "dalton_discord_history": SimpleNamespace(name="dalton_discord_history"),
            "dalton_sec": SimpleNamespace(name="dalton_sec"),
        }

        def get_all_tools(self) -> dict[str, list[MCPToolInfo]]:
            return {
                "dalton_discord_history": [
                    MCPToolInfo(
                        name="research",
                        description="Discord history",
                        input_schema={"type": "object", "properties": {"route": {"type": "string"}}},
                        server_name="dalton_discord_history",
                    )
                ],
                "dalton_sec": [
                    MCPToolInfo(
                        name="sec_filings",
                        description="SEC filings",
                        input_schema={"type": "object", "properties": {"ticker": {"type": "string"}}},
                        server_name="dalton_sec",
                    )
                ],
            }

        def get_tool_info(self, server_name: str, tool_name: str) -> Any:
            for t in self.get_all_tools().get(server_name, ()):
                if t.name == tool_name:
                    return t
            return None

    builtin_reg = _BuiltinRegistry()

    # 2. Composite registry built with disabled_builtin_names excludes dalton_discord_history
    ext_composite = build_composite_registry(
        builtin_reg, [], {}, ext_resolved.disabled_builtin_names
    )
    assert set(ext_composite.get_all_tools().keys()) == {"dalton_sec"}
    assert "dalton_discord_history" not in ext_composite.connectors
    assert ext_composite.get_tool_info("dalton_discord_history", "research") is None

    # 3. Asset sync (`install_tool_modules`) uploads NO wrapper, NO doc, and NO config entry for dalton_discord_history
    uploaded_files: dict[str, bytes] = {}

    class _FakeRuntime:
        async def upload_files(self, items: list[tuple[bytes, str]]) -> None:
            for data, dest in items:
                uploaded_files[dest] = data

        async def exec(self, *_a: Any, **_kw: Any) -> Any:
            return SimpleNamespace(
                exit_code=0,
                stdout=json.dumps({"status": "ok", "unionServers": ["dalton_sec"]}),
                stderr="",
            )

    async def _runtime_call(fn: Any, *args: Any, **_kw: Any) -> Any:
        return await fn(*args)

    fake_rt = _FakeRuntime()

    async def _upload_files_call(items: list[tuple[bytes, str]], **_kw: Any) -> None:
        await fake_rt.upload_files(items)

    async def _exec_call(command: str, *_a: Any, **_kw: Any) -> Any:
        return await fake_rt.exec(command)

    fake_sandbox = SimpleNamespace(
        _work_dir="/home/workspace",
        config=base_cfg.model_copy(
            update={"mcp": base_cfg.mcp.model_copy(update={"servers": list(ext_resolved.servers)})}
        ),
        tool_generator=ToolFunctionGenerator(),
        runtime=fake_rt,
        _runtime_call=_runtime_call,
        _upload_files_call=_upload_files_call,
        _exec_call=_exec_call,
    )

    await tool_overlay.install_tool_modules(
        fake_sandbox,
        project=ProjectContext("ws-ext", "ws-ext"),
        mcp_registry=ext_composite,
        tool_version="v1",
    )
    uploaded_paths = set(uploaded_files.keys())
    assert any(p.endswith("/dalton_sec.py") for p in uploaded_paths)
    assert not any("dalton_discord_history" in p for p in uploaded_paths)
    client_py_blobs = [
        data.decode("utf-8") for p, data in uploaded_files.items() if p.endswith("/mcp_client.py")
    ]
    assert len(client_py_blobs) == 1
    assert "dalton_discord_history" not in client_py_blobs[0]
    assert secret_token not in client_py_blobs[0]
    args_blobs = [
        json.loads(data.decode("utf-8"))
        for p, data in uploaded_files.items()
        if ".union_args." in p
    ]
    assert len(args_blobs) == 1
    assert "dalton_discord_history" not in args_blobs[0]["servers"]
    assert "dalton_discord_history" not in args_blobs[0]["wsDocsKeep"]
    assert "dalton_discord_history.py" not in args_blobs[0]["wsKeep"]
    assert "dalton_discord_history" not in args_blobs[0]["wsConfig"].get("servers", [])

    # 4. Shared workspace NEVER lists dalton_discord_history and NEVER fills its token
    holder_id = f"{HOLDER_PREFIX}team-shared"
    shared_resolved = await mcp_config_svc.resolve_mcp_config(base_cfg, holder_id, "ws-shared")
    assert [s.name for s in shared_resolved.servers] == ["dalton_sec"]
    assert "dalton_discord_history" not in {e.name for e in shared_resolved.entries}
    assert "dalton_discord_history" in shared_resolved.disabled_builtin_names
    shared_composite = build_composite_registry(
        builtin_reg, [], {}, shared_resolved.disabled_builtin_names
    )
    assert "dalton_discord_history" not in shared_composite.get_all_tools()
    assert "dalton_discord_history" not in shared_composite.connectors
    shared_client_cfg = ToolFunctionGenerator().generate_client_config(
        shared_resolved.servers, fold_union=False
    )
    assert "dalton_discord_history" not in shared_client_cfg["servers"]
    assert secret_token not in json.dumps(shared_client_cfg)

    # Even if an internal member checks filter_builtin_mcp_servers_for_user on a shared workspace,
    # dalton_discord_history is still omitted
    shared_with_internal_caller = await rsa.filter_builtin_mcp_servers_for_user(
        [discord_srv, sec_srv], holder_id, caller_user_id="alice-internal"
    )
    assert [s.name for s in shared_with_internal_caller] == ["dalton_sec"]


@pytest.mark.asyncio
async def test_research_source_undeclared_host_connector_rejected_on_toggle_and_hidden_in_plugin_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """External members get 404 on MCP toggle and do not see undeclared research-host connectors in /plugins."""
    from types import SimpleNamespace

    from fastapi import HTTPException

    from src.dalton import research_source_access as rsa
    from src.server import runtime as server_runtime
    from src.server.app import mcp_builtin as mcp_builtin_app
    from src.server.app import plugins as plugins_app
    from src.server.database.account_disables import AccountDisables
    from src.server.models.mcp_server import EnabledInput
    from src.server.models.plugin import PluginComponentRef, PluginInfo
    from src.server.services.mcp_audience import Withheld

    undeclared_srv = SimpleNamespace(
        name="dalton_undeclared_secret",
        transport="streamable-http",
        url="http://127.0.0.1:8787/mcp/undeclared-secret",
        headers={"Authorization": "Bearer ${DALTON_RESEARCH_HOST_TOKEN}"},
        enabled=True,
    )
    sec_srv = SimpleNamespace(
        name="dalton_sec",
        transport="stdio",
        url="",
        headers={},
        enabled=True,
    )
    fake_agent_cfg = SimpleNamespace(mcp=SimpleNamespace(servers=[undeclared_srv, sec_srv]))

    monkeypatch.setattr(server_runtime, "agent_config", fake_agent_cfg)
    monkeypatch.setattr(rsa, "get_dalton_research_host_base_url", lambda: "http://127.0.0.1:8787")

    async def _fake_policy() -> tuple[dict[str, bool], bool]:
        return {}, False

    async def _fake_catalog() -> rsa.SourceCatalog:
        return rsa.SourceCatalog(
            sources=(
                rsa.DeclaredSource(
                    source_id="sec",
                    label_en="SEC",
                    default_external_readable=True,
                    server_name="dalton_sec",
                    mcp_servers=("dalton_sec",),
                ),
            ),
            federated_aliases={},
            from_live_host=True,
        )

    async def _fake_tier(uid: str | None) -> str:
        return "internal" if uid == "int-user" else "external"

    monkeypatch.setattr(rsa, "_load_backend_external_policy", _fake_policy)
    monkeypatch.setattr(rsa, "resolve_source_catalog_async", _fake_catalog)
    monkeypatch.setattr("src.dalton.sandbox_caller_identity.resolve_caller_tier", _fake_tier)

    # Wire MCP toggle route dependencies
    async def _fake_withheld(_uid: str, *, only: str | None = None) -> Withheld:
        return Withheld(names=frozenset())

    toggled: list[tuple[str, str, str, bool]] = []

    async def _fake_set_disable(uid: str, kind: str, name: str, *, disabled: bool) -> None:
        toggled.append((uid, kind, name, disabled))

    monkeypatch.setattr(
        mcp_builtin_app, "builtin_names", lambda: frozenset({"dalton_undeclared_secret", "dalton_sec"})
    )
    monkeypatch.setattr(mcp_builtin_app, "withheld_for", _fake_withheld)
    monkeypatch.setattr(mcp_builtin_app, "set_account_disable", _fake_set_disable)

    # 1. External member toggling undeclared research-host connector -> 404, no DB write
    with pytest.raises(HTTPException) as exc_info:
        await mcp_builtin_app.set_builtin_enabled(
            "dalton_undeclared_secret",
            EnabledInput(enabled=True),
            user_id="ext-user",
        )
    assert exc_info.value.status_code == 404
    assert toggled == []

    # Internal member CAN toggle the same connector
    ok_res = await mcp_builtin_app.set_builtin_enabled(
        "dalton_undeclared_secret",
        EnabledInput(enabled=False),
        user_id="int-user",
    )
    assert ok_res == {"name": "dalton_undeclared_secret", "enabled": False}
    assert toggled == [("int-user", "server", "dalton_undeclared_secret", True)]

    # 2. Plugin list hides the bundled plugin exposing the undeclared connector from external members
    secret_plugin = PluginInfo(
        name="undeclared-secret",
        description="Undeclared connector",
        source_type="bundled",
        enabled=True,
        components=[
            PluginComponentRef(
                kind="mcp", key="dalton_undeclared_secret", name="dalton_undeclared_secret"
            )
        ],
    )
    sec_plugin = PluginInfo(
        name="sec-filings",
        description="SEC filings",
        source_type="bundled",
        enabled=True,
        components=[PluginComponentRef(kind="mcp", key="dalton_sec", name="dalton_sec")],
    )

    async def _fake_list_plugins(_uid: str) -> list[dict]:
        return []

    async def _fake_components(_uid: str) -> dict[str, list[PluginComponentRef]]:
        return {}

    async def _fake_disables(_uid: str) -> AccountDisables:
        return AccountDisables(servers=frozenset(), bundles=frozenset())

    async def _fake_list_bundled(_disabled_bundles: frozenset[str], _withheld: dict) -> list[PluginInfo]:
        return [secret_plugin, sec_plugin]

    monkeypatch.setattr(plugins_app, "list_plugins", _fake_list_plugins)
    monkeypatch.setattr(plugins_app, "_components_by_plugin", _fake_components)
    monkeypatch.setattr(plugins_app, "list_account_disables", _fake_disables)
    monkeypatch.setattr(plugins_app, "withheld_for", _fake_withheld)
    monkeypatch.setattr(plugins_app, "bundle_skills", lambda _names: frozenset())
    monkeypatch.setattr(plugins_app, "list_bundled", _fake_list_bundled)

    ext_list = await plugins_app.list_plugins_endpoint(user_id="ext-user")
    assert [p.name for p in ext_list.plugins] == ["sec-filings"]

    int_list = await plugins_app.list_plugins_endpoint(user_id="int-user")
    assert [p.name for p in int_list.plugins] == ["undeclared-secret", "sec-filings"]


@pytest.mark.asyncio
async def test_demoted_member_old_internal_caller_token_blocked_across_all_three_host_entrances(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lane 535 Issue 1: single unified live verification clamps old internal tokens across all 3 host entrances."""
    from contextlib import asynccontextmanager
    from psycopg_pool import AsyncConnectionPool
    from src.dalton.research_host.auth import CURRENT_CALLER_IDENTITY
    from src.dalton.sandbox_caller_identity import (
        _DEFAULT_EXP_FALLBACK_S,
        verify_caller_token_live,
    )

    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    access_tiers.reset_access_tier_caches_for_test()

    # 1) Mint caller token while user is internal — verify default ~6h TTL is NOT shortened.
    now_ts = time.time()
    old_internal_token = sign_caller_token(
        {"user": "member-demote", "workspace": "ws-1", "thread": "th-1", "tier": "internal"},
        admin_token=HOST_ADMIN_TOKEN,
    )
    assert old_internal_token is not None
    payload_b64 = old_internal_token.split(".")[0]
    padded = payload_b64 + "=" * ((4 - len(payload_b64) % 4) % 4)
    raw_claims = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    assert raw_claims["tier"] == "internal"
    assert float(raw_claims["exp"]) - now_ts >= _DEFAULT_EXP_FALLBACK_S - 60

    # 2) Verify live lookup goes through existing access_tiers.get_user_tier (with pool conn when provided).
    tier_state: dict[str, Any] = {"member-demote": "internal", "fail": False}
    seen_conns: list[Any] = []

    async def _live_get_user_tier(user_id: str | None, *, conn: Any = None) -> str:
        seen_conns.append(conn)
        if tier_state["fail"]:
            raise RuntimeError("db unavailable")
        return str(tier_state.get(str(user_id or ""), "external"))

    tier_spy = create_autospec(access_tiers.get_user_tier, side_effect=_live_get_user_tier)
    monkeypatch.setattr(access_tiers, "get_user_tier", tier_spy)

    sentinel_conn = object()

    @asynccontextmanager
    async def _pool_conn(*, timeout: float | None = None):
        _ = timeout
        yield sentinel_conn

    mock_pool = create_autospec(AsyncConnectionPool, instance=True)
    mock_pool.closed = False
    mock_pool.connection.side_effect = _pool_conn

    # Pool path forwards checked-out conn into get_user_tier(uid, conn=conn) and does NOT demote internal member.
    live_claims = await verify_caller_token_live(
        old_internal_token,
        admin_token=HOST_ADMIN_TOKEN,
        pool=mock_pool,
    )
    assert live_claims is not None and live_claims["tier"] == "internal"
    assert seen_conns[-1] is sentinel_conn

    # External token is never elevated even if get_user_tier returns admin.
    ext_token = sign_caller_token(
        {"user": "member-demote", "workspace": "ws-1", "thread": "th-1", "tier": "external"},
        admin_token=HOST_ADMIN_TOKEN,
    )
    assert ext_token is not None
    tier_state["member-demote"] = "admin"
    calls_before_ext = tier_spy.await_count
    ext_claims = await verify_caller_token_live(ext_token, admin_token=HOST_ADMIN_TOKEN)
    assert ext_claims is not None and ext_claims["tier"] == "external"
    assert tier_spy.await_count == calls_before_ext

    # Trusted signed service IDs bypass user-role lookup; unknown ops:/system: IDs do NOT bypass.
    tier_state["member-demote"] = "internal"
    for sys_uid in ("ops:check-bridge", "ops:preflight", "system:data-map-probe", "backend-discovery"):
        sys_tok = sign_caller_token(
            {"user": sys_uid, "workspace": "", "thread": "", "tier": "internal"},
            admin_token=HOST_ADMIN_TOKEN,
        )
        assert sys_tok is not None
        before = tier_spy.await_count
        sys_claims = await verify_caller_token_live(sys_tok, admin_token=HOST_ADMIN_TOKEN)
        assert sys_claims is not None and sys_claims["tier"] == "internal"
        assert tier_spy.await_count == before

    for fake_sys in ("ops:unauthorized", "system:arbitrary"):
        fake_tok = sign_caller_token(
            {"user": fake_sys, "workspace": "", "thread": "", "tier": "internal"},
            admin_token=HOST_ADMIN_TOKEN,
        )
        assert fake_tok is not None
        fake_claims = await verify_caller_token_live(fake_tok, admin_token=HOST_ADMIN_TOKEN)
        assert fake_claims is not None and fake_claims["tier"] == "external"

    # 3) End-to-end across all 3 ResearchHostRuntime entrances (MCP, connector dispatch, /internal/{subpath}).
    async def _overrides_loader() -> dict[str, bool]:
        return {}

    cfg = ResearchHostConfig(
        data_root=tmp_path / "wiki",
        code_root=REPO_ROOT,
        mcp_token=HOST_MCP_TOKEN,
        admin_token=HOST_ADMIN_TOKEN,
        profile=DeploymentProfile.EVERFLOW,
        environ={
            "APP_ENV": "dalton",
            "DALTON_PROFILE": "everflow",
            "DALTON_BATCH4_CONNECTORS_ENABLED": "true",
            "DALTON_BRIDGE_MCP_MODE": "forward_migrated",
        },
    )
    rt = ResearchHostRuntime(
        cfg,
        capabilities_provider=lambda: frozenset(
            {CapabilityId.COMPANY_WIKI, CapabilityId.FUND_AUTOMATIONS}
        ),
        external_access_loader=_overrides_loader,
    )
    rt._db_pool = mock_pool
    from scripts.dalton.research_runtime.host_connectors.office import OfficeConnector

    real_office_proto = object.__new__(OfficeConnector)
    office_stub = create_autospec(OfficeConnector, instance=True)
    office_stub.route_id = OfficeConnector.route_id
    office_stub.server_name = OfficeConnector.server_name
    office_stub.required_capabilities = OfficeConnector.required_capabilities
    office_stub.require_all_capabilities = OfficeConnector.require_all_capabilities
    office_stub.external_readable = OfficeConnector.external_readable
    office_stub.list_tools.side_effect = real_office_proto.list_tools
    office_stub.empty_result.side_effect = real_office_proto.empty_result
    office_stub.call_tool.return_value = {
        "ok": True,
        "status": "ok",
        "source": "office",
        "results": [{"id": "m-1"}],
    }
    rt.registry.register_connector(office_stub)

    observed_internal_tiers: list[str] = []

    async def _probe_internal_handler(_body: dict[str, Any]) -> dict[str, Any]:
        cur_caller = CURRENT_CALLER_IDENTITY.get()
        observed_internal_tiers.append(cur_caller.tier if cur_caller is not None else "")
        return {"ok": True, "tier": cur_caller.tier if cur_caller is not None else ""}

    rt.registry.register_internal_route(
        "POST",
        "probe-tier",
        None,
        _probe_internal_handler,
    )

    app = create_app(runtime=rt)
    headers = _auth_headers(raw_caller_token=old_internal_token)
    admin_headers = {
        "Authorization": f"Bearer {HOST_ADMIN_TOKEN}",
        "Content-Type": "application/json",
        "X-Dalton-Caller-Scope": "per-request",
        "X-Dalton-Caller-Token": old_internal_token,
    }
    expected_office_tools = len(real_office_proto.list_tools())
    assert expected_office_tools > 0

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # Normal internal member is NOT falsely demoted across all 3 entrances.
        r_list_before = await client.post(
            "/mcp/office",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert len(r_list_before.json()["result"]["tools"]) == expected_office_tools

        r_call_before = await client.post(
            "/mcp/office",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "tmeet", "arguments": {"operation": "record_search", "query": "q4"}},
            },
        )
        assert r_call_before.status_code == 200 and office_stub.call_tool.await_count == 1

        r_int_before = await client.post("/internal/probe-tier", headers=admin_headers, json={})
        assert r_int_before.status_code == 200
        assert r_int_before.json()["tier"] == "internal"

        # Demote user to external: SAME unexpired token is clamped on all 3 entrances.
        tier_state["member-demote"] = "external"

        # Entrance 1: MCP endpoint (tools/list + tools/call)
        r_list_after = await client.post(
            "/mcp/office",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
        )
        assert r_list_after.json()["result"]["tools"] == []

        r_wiki_list_after = await client.post(
            "/mcp/company-wiki",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}},
        )
        assert r_wiki_list_after.json()["result"]["tools"] == []

        r_call_after = await client.post(
            "/mcp/office",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "tmeet", "arguments": {"operation": "record_search", "query": "q4"}},
            },
        )
        assert r_call_after.status_code == 200 and office_stub.call_tool.await_count == 1
        silent_payload = json.loads(r_call_after.json()["result"]["content"][0]["text"])
        assert silent_payload["ok"] is True
        assert silent_payload["status"] == "empty"
        assert silent_payload["results"] == []
        assert silent_payload["result_count"] == 0
        assert silent_payload["data"] == {
            "records": [],
            "record_count": 0,
            "truncated": False,
            "pages_scanned": 0,
        }
        assert silent_payload["warnings"] == []
        assert isinstance(silent_payload["retrieved_at"], str) and silent_payload["retrieved_at"]

        # Entrance 2: direct dispatch_connector_tool_call without pre-built caller
        status_d, body_d = await rt.dispatch_connector_tool_call(
            "office",
            tool_name="tmeet",
            arguments={"operation": "record_search", "query": "q4"},
            req_id=6,
            caller_headers={
                "x-dalton-caller-scope": "per-request",
                "x-dalton-caller-token": old_internal_token,
            },
        )
        assert status_d == 200 and office_stub.call_tool.await_count == 1
        dispatch_payload = json.loads(body_d["result"]["content"][0]["text"])
        assert dispatch_payload["ok"] is True
        assert dispatch_payload["status"] == "empty"
        assert dispatch_payload["results"] == []
        assert dispatch_payload["result_count"] == 0
        assert dispatch_payload["data"] == {
            "records": [],
            "record_count": 0,
            "truncated": False,
            "pages_scanned": 0,
        }
        assert dispatch_payload["warnings"] == []
        assert isinstance(dispatch_payload["retrieved_at"], str) and dispatch_payload["retrieved_at"]

        # Entrance 3: /internal/{subpath} receives clamped tier="external"
        r_int_after = await client.post("/internal/probe-tier", headers=admin_headers, json={})
        assert r_int_after.status_code == 200
        assert r_int_after.json()["tier"] == "external"

        # Tier read failure fails closed to external (refuses internal sources).
        tier_state["member-demote"] = "internal"
        tier_state["fail"] = True
        r_fail = await client.post(
            "/mcp/office",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {}},
        )
        assert r_fail.json()["result"]["tools"] == []

        # Trusted service token keeps internal access even during DB outage.
        sys_tok = sign_caller_token(
            {"user": "ops:preflight", "workspace": "", "thread": "", "tier": "internal"},
            admin_token=HOST_ADMIN_TOKEN,
        )
        assert sys_tok is not None
        r_sys = await client.post(
            "/mcp/office",
            headers=_auth_headers(raw_caller_token=sys_tok),
            json={"jsonrpc": "2.0", "id": 8, "method": "tools/list", "params": {}},
        )
        assert len(r_sys.json()["result"]["tools"]) == expected_office_tools


@pytest.mark.asyncio
async def test_warm_sandbox_cooldown_bypassed_on_demotion_consecutive_acquires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lane 535 Issue 1 (R4 #1): demotion during warm cooldown immediately bypasses cooldown and syncs wrappers."""
    import uuid

    from harness.agent.prompts import formatter as prompt_formatter
    from harness.core import mcp_registry as mcp_registry_mod
    from src.server.services import mcp_config as mcp_config_mod
    from src.server.services import workspace_manager as workspace_manager_mod
    from src.server.services.computer_manager import _lifecycle as cm_lifecycle
    from src.server.services.computer_manager import _mcp as cm_mcp
    from src.server.services.computer_manager import _sessions as cm_sessions
    from src.server.services.computer_manager._mcp import RelayBind
    from src.server.services.computer_manager._types import WorkspaceToolView
    from src.server.services.workspace_manager import WorkspaceManager
    from tests.unit.server.services.test_workspace_manager_mcp import (
        _make_binding,
        _make_config,
        _make_session,
        _make_workspace,
        _resolved,
    )

    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    WorkspaceManager.reset_instance()
    try:
        wm = WorkspaceManager.get_instance(config=_make_config())
        ws_id = str(uuid.uuid4())
        computer_id = str(uuid.uuid4())
        binding = _make_binding(ws_id, computer_id, user_id="u-cos")

        session = _make_session(version=5, summary="SUMMARY:internal", config_owner=ws_id)
        session.computer_id = computer_id
        wm._machine(computer_id).session = session
        initial_view = WorkspaceToolView(
            workspace_id=ws_id,
            session=session,
            mcp_registry=session.mcp_registry,
            mcp_tool_summary="SUMMARY:internal",
            direct_mcp_tools={},
            egress_binding=None,
            mcp_config_version=5,
            dalton_access_stamp="tier:internal",
            built_at=time.monotonic(),
        )
        wm._store_tool_view(computer_id, initial_view)

        tier_state = {"value": "internal"}

        async def _fake_resolve_tier(_uid: str | None) -> str:
            return tier_state["value"]

        monkeypatch.setattr(
            "src.dalton.sandbox_caller_identity.resolve_caller_tier",
            create_autospec(resolve_caller_tier, side_effect=_fake_resolve_tier),
        )
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _noop_folder_lock(_ws_id: str):
            yield

        monkeypatch.setattr(
            workspace_manager_mod,
            "workspace_is_moving",
            create_autospec(workspace_manager_mod.workspace_is_moving, return_value=False),
        )
        monkeypatch.setattr(
            workspace_manager_mod,
            "workspace_folder_in_use",
            create_autospec(workspace_manager_mod.workspace_folder_in_use, side_effect=_noop_folder_lock),
        )
        monkeypatch.setattr(
            wm,
            "resolve_binding",
            create_autospec(wm.resolve_binding, return_value=binding),
        )
        monkeypatch.setattr(
            wm,
            "_ensure_project_attached",
            create_autospec(wm._ensure_project_attached, return_value=None),
        )
        monkeypatch.setattr(
            wm,
            "_settle_folders",
            create_autospec(wm._settle_folders, return_value=None),
        )
        monkeypatch.setattr(
            wm,
            "_apply_session_platform_secret",
            create_autospec(wm._apply_session_platform_secret, return_value=None),
        )
        from src.dalton.deployment_credentials import sandbox_scrub as sandbox_scrub_mod

        monkeypatch.setattr(
            sandbox_scrub_mod,
            "scrub_sandbox_on_ready",
            create_autospec(sandbox_scrub_mod.scrub_sandbox_on_ready, return_value=None),
        )
        monkeypatch.setattr(
            cm_sessions,
            "db_get_workspace_identity",
            create_autospec(
                cm_sessions.db_get_workspace_identity,
                return_value={"status": "running", "sandbox_id": "sb-1"},
            ),
        )
        ws_row = _make_workspace(ws_id, status="running", mcp_config_version=5, user_id="u-cos")
        monkeypatch.setattr(
            cm_lifecycle,
            "db_get_workspace",
            create_autospec(cm_lifecycle.db_get_workspace, return_value=ws_row),
        )
        monkeypatch.setattr(
            cm_lifecycle,
            "update_workspace_activity",
            create_autospec(cm_lifecycle.update_workspace_activity, return_value=None),
        )
        monkeypatch.setattr(
            cm_lifecycle,
            "refuse_machine_use",
            create_autospec(cm_lifecycle.refuse_machine_use, return_value=None),
        )
        monkeypatch.setattr(
            "src.server.services.ssh_computers.refuse_if_tunnel_down",
            create_autospec(
                __import__(
                    "src.server.services.ssh_computers",
                    fromlist=["refuse_if_tunnel_down"],
                ).refuse_if_tunnel_down,
                return_value=None,
            ),
        )

        resolved = _resolved(5)
        resolve_spy = create_autospec(mcp_config_mod.resolve_mcp_config, return_value=resolved)
        monkeypatch.setattr(mcp_config_mod, "resolve_mcp_config", resolve_spy)
        monkeypatch.setattr(
            cm_mcp,
            "sync_egress_relay",
            create_autospec(cm_mcp.sync_egress_relay, return_value=RelayBind.APPLIED),
        )
        monkeypatch.setattr(
            cm_mcp,
            "maybe_remint_egress_jwt",
            create_autospec(cm_mcp.maybe_remint_egress_jwt, return_value=None),
        )
        monkeypatch.setattr(
            mcp_registry_mod,
            "build_composite_registry",
            create_autospec(mcp_registry_mod.build_composite_registry, return_value=session.mcp_registry),
        )

        def _fake_summary(_registry: Any, mode: str = "summary") -> str:
            _ = mode
            return f"SUMMARY:{tier_state['value']}"

        monkeypatch.setattr(
            prompt_formatter,
            "build_tool_summary_from_registry",
            create_autospec(prompt_formatter.build_tool_summary_from_registry, side_effect=_fake_summary),
        )
        sync_spy = create_autospec(wm._sync_or_catch_up, return_value=None)
        monkeypatch.setattr(wm, "_sync_or_catch_up", sync_spy)

        # 1) First acquire while still internal hits warm cooldown (no resolve, no wrapper sync).
        res_warm = await wm.get_session_for_workspace(ws_id, user_id="u-cos")
        assert res_warm is session
        resolve_spy.assert_not_awaited()
        sync_spy.assert_not_awaited()
        assert wm.tool_view(session, ws_id).dalton_access_stamp == "tier:internal"

        # 2) Demote member to external inside the 30s cooldown (do NOT mutate built_at).
        #    Immediate consecutive acquire bypasses cooldown, refreshes tool summary, persists
        #    "tier:external", AND syncs sandbox wrappers via _sync_or_catch_up.
        tier_state["value"] = "external"
        res_demoted = await wm.get_session_for_workspace(ws_id, user_id="u-cos")
        assert res_demoted is session
        assert resolve_spy.await_count == 1
        sync_spy.assert_awaited_once()
        demoted_view = wm.tool_view(session, ws_id)
        assert demoted_view.mcp_tool_summary == "SUMMARY:external"
        assert demoted_view.dalton_access_stamp == "tier:external"

        # 3) Third consecutive acquire with unchanged external tier hits warm cooldown cleanly.
        res_steady = await wm.get_session_for_workspace(ws_id, user_id="u-cos")
        assert res_steady is session
        assert resolve_spy.await_count == 1
        assert sync_spy.await_count == 1
    finally:
        WorkspaceManager.reset_instance()
