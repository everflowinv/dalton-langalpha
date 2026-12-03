"""Unit tests for lane 197: external account research-host datasource access gating.

Covers:
1. External & anonymous callers are refused on ``company-wiki`` and ``office`` with
   structured ``{"error": "source_not_available", ...}`` and positive message.
2. External callers can read ``alphaengine`` and all other external-readable sources;
   every shipped connector's ``external_readable`` declaration matches the 12-03 table.
3. Internal and admin callers can read every source (including ``company-wiki``,
   ``office``, and undeclared connectors).
4. ``federated`` skips non-external-readable sources for external callers without error
   and truthfully lists skipped sources in ``skipped_sources`` and ``source_status``;
   prefix/image reads belonging to internal-only sources are refused for external callers.
5. Undeclared connectors and undeclared federated sources fail closed (not external-readable).
6. Legacy caller tokens without ``tier`` claim verify as ``tier="external"``.
7. ``get_user_tier`` lookup failures fail closed to ``tier="external"`` across sandbox,
   automation, and turn signing helpers.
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


async def _build_runtime(tmp_path: Path) -> tuple[ResearchHostRuntime, _StubOfficeConnector, _StubAlphaEngineConnector, _UndeclaredCustomConnector, list[str]]:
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
        profile=DeploymentProfile.EVERFLOW,
        environ={
            "APP_ENV": "dalton",
            "DALTON_PROFILE": "everflow",
            "DALTON_BATCH4_CONNECTORS_ENABLED": "true",
            "DALTON_BRIDGE_MCP_MODE": "forward_migrated",
        },
    )
    rt = ResearchHostRuntime(cfg, capabilities_provider=lambda: active_caps)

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
                # company-wiki -> denied
                code, rpc, payload = await _mcp_call(
                    client,
                    "/mcp/company-wiki",
                    headers=hdrs,
                    tool_name="search",
                    arguments={"query": "Rubin"},
                )
                assert code == 403, f"{caller_label} company-wiki should be 403"
                assert rpc["result"]["isError"] is True
                assert payload["ok"] is False
                assert payload["error"] == "source_not_available"
                assert payload["error_code"] == "source_not_available"
                assert "内部" in payload["message"]

                # office -> denied before connector runs
                code, rpc, payload = await _mcp_call(
                    client,
                    "/mcp/office",
                    headers=hdrs,
                    tool_name="tmeet",
                    arguments={"action": "record_search", "query": "earnings"},
                )
                assert code == 403, f"{caller_label} office should be 403"
                assert rpc["result"]["isError"] is True
                assert payload["error"] == "source_not_available"
                assert "内部" in payload["message"]
                assert office_conn.calls == []

                # undeclared connector -> denied by default
                code, rpc, payload = await _mcp_call(
                    client,
                    "/mcp/guidepoint",
                    headers=hdrs,
                    tool_name="search",
                    arguments={"query": "test"},
                )
                assert code == 403, f"{caller_label} undeclared connector should be 403"
                assert rpc["result"]["isError"] is True
                assert payload["error"] == "source_not_available"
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

            # 4a. Default fanout search for external: skips company-wiki, queries alphaengine, no error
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
            assert payload["skipped_sources"] == ["company-wiki"]
            assert payload["source_status"]["company-wiki"]["status"] == "skipped"
            assert payload["source_status"]["company-wiki"]["reason"] == "source_not_available"
            assert payload["source_status"]["alphaengine"]["ok"] is True
            assert payload["alphaengine"]["results"][0]["document_id"] == "alphaengine:100"

            # 4b. Explicit sources=['company-wiki'] for external: skipped, empty, ok=True (no error)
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
            assert payload["skipped_sources"] == ["company-wiki"]
            assert called_legs == []

            # 4c. Federated read of wiki:1 for external -> refused with source_not_available
            code, rpc, payload = await _mcp_call(
                client,
                "/mcp/federated",
                headers=ext_hdrs,
                tool_name="read",
                arguments={"document": "wiki:1"},
            )
            assert code == 403
            assert rpc["result"]["isError"] is True
            assert payload["error"] == "source_not_available"

            # 4c2. Federated read of company-wiki-owned image:1 -> refused for external, allowed for internal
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
            assert code == 403
            assert rpc["result"]["isError"] is True
            assert payload["error"] == "source_not_available"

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
            code, _rpc, wiki_err = await _mcp_call(
                client,
                "/mcp/company-wiki",
                headers=hdrs,
                tool_name="search",
                arguments={"query": "Rubin"},
            )
            assert code == 403 and wiki_err["error"] == "source_not_available"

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
    from ptc_agent.agent.tools.code_execution import _bound_caller_identity, _resolve_caller_tier

    cfg = {"configurable": {"user_id": "user-123", "workspace_id": "ws-1", "thread_id": "th-1"}}
    resolved = await _resolve_caller_tier(cfg)
    assert resolved == "external"
    with _bound_caller_identity(cfg, "th-1", tier=resolved):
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
