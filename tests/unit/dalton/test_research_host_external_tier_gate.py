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
from src.dalton.research_host.auth import CallerIdentity, verify_caller_token as host_verify_caller_token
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

            # 4c2. Federated read of company-wiki-owned image:1 -> silent empty for external, allowed for internal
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
                    "INSERT INTO assets (sha, path, preview_path, width, height, mime, size_bytes, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (sha, rel_img, rel_img, 100, 100, "image/jpeg", len(img_bytes), "2026-12-01T00:00:00Z"),
                )
                conn.execute(
                    "INSERT INTO refs (id, asset_sha, source, doc_key, title, date, metadata, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (1, sha, "company-wiki", "wiki:1", "Wiki Chart", "2026-12-01", "{}", "2026-12-01T00:00:00Z"),
                )
                conn.commit()
            code, rpc, payload = await _mcp_call(
                client,
                "/mcp/federated",
                headers=ext_hdrs,
                tool_name="read",
                arguments={"document": "image:1"},
            )
            assert code == 200
            assert rpc["result"]["isError"] is False
            assert payload["ok"] is True
            assert payload["status"] == "empty"
            assert payload["document"] is None
            assert "error" not in payload
            assert "source_not_available" not in json.dumps(payload, ensure_ascii=False)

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

    host_id = host_verify_caller_token(legacy_tok, admin_secrets=(HOST_ADMIN_TOKEN,))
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
    from ptc_agent.agent.tools.code_execution import _abound_caller_identity

    cfg = {"configurable": {"user_id": "user-123", "workspace_id": "ws-1", "thread_id": "th-1"}}
    async with _abound_caller_identity(cfg, "th-1"):
        env = caller_env()
    tok = env["DALTON_CALLER_TOKEN"]
    verified = host_verify_caller_token(tok, admin_secrets=(HOST_ADMIN_TOKEN,))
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
        cid = host_verify_caller_token(signed_env["DALTON_CALLER_TOKEN"], admin_secrets=(HOST_ADMIN_TOKEN,))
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
    cid = host_verify_caller_token(call_hdrs["x-dalton-caller-token"], admin_secrets=(HOST_ADMIN_TOKEN,))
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
    discovered = rsa.discover_local_research_sources(profile=DeploymentProfile.EVERFLOW, environ=env)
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

    monkeypatch.setenv("DALTON_ENABLED", "true")
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-enc-key-lane197-32bytes-ok!")
    monkeypatch.setattr(dc_router, "is_dalton_enabled", create_autospec(dc_router.is_dalton_enabled, return_value=True))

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
    monkeypatch.setattr(rsa, "is_dalton_enabled", create_autospec(rsa.is_dalton_enabled, return_value=True))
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

    # <data_map> filtering strips unreadable sources for external users
    sample_md = (
        "| source | desc |\n"
        "| --- | --- |\n"
        "| company-wiki | 公司资料库 |\n"
        "| tmeet | 腾讯会议 |\n"
        "| alphaengine | 卖方研报 |\n"
    )
    filtered_md = rsa.filter_data_map_for_external_user(
        sample_md,
        unreadable_sources=frozenset({"company-wiki", "office"}),
    )
    assert "company-wiki" not in filtered_md
    assert "tmeet" not in filtered_md
    assert "alphaengine" in filtered_md
    cache.update_overrides({})
