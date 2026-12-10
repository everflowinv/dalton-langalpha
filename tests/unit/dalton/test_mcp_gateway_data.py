"""Unit tests for MCP gateway Step 3: research client, 8 core data tools, and Everflow extra plugin."""

from __future__ import annotations

import contextlib
import hashlib
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

from fastapi import HTTPException
import httpx
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult
import pytest

from src.dalton.mcp_gateway import (
    agent_tools,
    data_tools,
    guards,
    research_client,
    server as mcp_server_mod,
)
from src.dalton.monitors.models import MonitorRecord
from src.dalton.sandbox_caller_identity import verify_caller_token
from src.server.dependencies.principal import Principal
from src.tools.market_data import implementations as market_impl
from src.tools.sec import edgar as sec_edgar

REPO_ROOT = Path(__file__).resolve().parents[3]
EXTRA_PLUGINS_DIR = (
    REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "extra_plugins"
)

EXPECTED_CORE_DATA_TOOLS: frozenset[str] = frozenset(
    {
        "research_search",
        "research_read",
        "get_market_data",
        "get_financials",
        "sec_filings",
        "get_macro_data",
        "search",
        "fetch",
    }
)
EVERFLOW_PLUGIN_TOOLS: frozenset[str] = frozenset(
    {
        "transcript_lookup",
        "get_consensus_estimates",
        "cnhk_filings",
    }
)


# ---------------------------------------------------------------------------
# Test Helpers (Fake Redis + Principal Context + Tool Invocation)
# ---------------------------------------------------------------------------


class _FakeRedisClient:
    """Minimal async Redis double for fixed-window rate limits and daily quotas."""

    def __init__(self) -> None:
        self.store: dict[str, Any] = {}
        self.ttls: dict[str, int] = {}

    async def incr(self, key: str) -> int:
        val = int(self.store.get(key, 0)) + 1
        self.store[key] = val
        return val

    async def expire(self, key: str, ttl: int) -> bool:
        self.ttls[key] = ttl
        return True


class _FakeCacheWrapper:
    def __init__(self, client: _FakeRedisClient | None, *, enabled: bool = True) -> None:
        self.enabled = enabled
        self.client = client


def _make_principal(
    user_id: str = "ext-user-1",
    *,
    scopes: tuple[str, ...] = ("agent:read", "data:read", "agent:run"),
    client_id: str = "https://client.example/oauth.json",
) -> Principal:
    return Principal(
        user_id=user_id,
        auth="oauth",
        client_id=client_id,
        scopes=scopes,
    )


@contextlib.contextmanager
def _bind_principal(
    principal: Principal,
    grant_id: str | None = "11111111-1111-1111-1111-111111111111",
):
    p_tok = mcp_server_mod._current_principal.set(principal)
    g_tok = mcp_server_mod._current_grant_id.set(grant_id)
    try:
        yield
    finally:
        mcp_server_mod._current_principal.reset(p_tok)
        mcp_server_mod._current_grant_id.reset(g_tok)


async def _call_tool(
    server: MCPServer,
    tool_name: str,
    arguments: dict[str, Any],
) -> tuple[bool, dict[str, Any]]:
    raw = await server.call_tool(tool_name, arguments)
    if isinstance(raw, CallToolResult):
        payload = raw.structured_content
        if not isinstance(payload, dict) and raw.content:
            payload = json.loads(raw.content[0].text)  # type: ignore[union-attr]
        return bool(raw.is_error), payload if isinstance(payload, dict) else {}
    if isinstance(raw, dict):
        return False, raw
    return False, {"result": raw}


@pytest.fixture
def patched_guards(monkeypatch: pytest.MonkeyPatch) -> tuple[_FakeRedisClient, list[dict[str, Any]]]:
    """Wire fake Redis, non-DB audit capture, and default external tier."""
    redis = _FakeRedisClient()
    audit_records: list[dict[str, Any]] = []

    monkeypatch.setattr(guards, "get_cache_client", lambda: _FakeCacheWrapper(redis))

    async def _tier(_uid: str) -> str:
        return "external"

    monkeypatch.setattr(guards, "get_user_tier", _tier)
    monkeypatch.setattr(agent_tools, "get_user_tier", _tier)

    async def _capture_audit(rec: dict[str, Any]) -> None:
        audit_records.append(rec)

    monkeypatch.setattr(guards, "_write_audit_log_row", _capture_audit)
    monkeypatch.setenv("DALTON_PUBLIC_URL", "https://dalton.example.com")
    research_client.reset_research_host_client()
    return redis, audit_records


# ---------------------------------------------------------------------------
# 1. Core registration without Everflow plugin + optional plugin loading
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_core_tools_register_without_everflow_plugin(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Without DALTON_EXTRA_PLUGINS_DIR / Everflow plugin, all 8 core data tools still register."""
    monkeypatch.delenv("DALTON_EXTRA_PLUGINS_DIR", raising=False)
    monkeypatch.setenv("DALTON_PROFILE", "core")

    server = mcp_server_mod.create_mcp_server()
    tools = await server.list_tools()
    by_name = {t.name: t for t in tools}

    assert EXPECTED_CORE_DATA_TOOLS.issubset(by_name.keys())
    assert EVERFLOW_PLUGIN_TOOLS.isdisjoint(by_name.keys())

    for name in EXPECTED_CORE_DATA_TOOLS:
        ann = by_name[name].annotations
        assert ann is not None
        assert ann.read_only_hint is True
        assert ann.destructive_hint is False

    # Empty extra plugins dir also keeps core working cleanly.
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(tmp_path))
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    server2 = mcp_server_mod.create_mcp_server()
    by_name2 = {t.name: t for t in await server2.list_tools()}
    assert EXPECTED_CORE_DATA_TOOLS.issubset(by_name2.keys())
    assert EVERFLOW_PLUGIN_TOOLS.isdisjoint(by_name2.keys())


@pytest.mark.asyncio
async def test_everflow_plugin_loads_via_extra_plugins_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scanning DALTON_EXTRA_PLUGINS_DIR registers the 3 Everflow plugin tools in Everflow profile."""
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))

    server = mcp_server_mod.create_mcp_server()
    tools = await server.list_tools()
    by_name = {t.name: t for t in tools}

    assert EXPECTED_CORE_DATA_TOOLS.issubset(by_name.keys())
    assert EVERFLOW_PLUGIN_TOOLS.issubset(by_name.keys())

    for name in EVERFLOW_PLUGIN_TOOLS:
        ann = by_name[name].annotations
        assert ann is not None
        assert ann.read_only_hint is True
        assert ann.destructive_hint is False


# ---------------------------------------------------------------------------
# 2. Research host client carries signed caller token + 25s timeout
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_research_host_request_carries_signed_caller_token_and_25s_timeout(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """Every research-host call signs X-Dalton-Caller-Token via sign_caller_token with 25s timeout."""
    admin_secret = "test-admin-secret-for-caller-token"
    host_token = "test-research-host-bearer-token"
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", admin_secret)
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", host_token)
    # The gateway signs the caller's tier so the research host can gate sources.
    monkeypatch.setattr(
        research_client,
        "resolve_caller_tier",
        create_autospec(research_client.resolve_caller_tier, return_value="internal"),
    )

    fake_resp = create_autospec(httpx.Response, instance=True)
    fake_resp.status_code = 200
    fake_resp.json.return_value = {
        "jsonrpc": "2.0",
        "id": "req-1",
        "result": {
            "structuredContent": {
                "ok": True,
                "status": "ok",
                "results": [
                    {
                        "document_id": "wiki:nvda/overview.md",
                        "source": "company-wiki",
                        "title": "NVDA Overview",
                        "date": "2026-11-01",
                        "snippet": "Blackwell ramp details",
                        "rrf_score": 0.016,
                    }
                ],
                "source_status": {
                    "company-wiki": {"ok": True, "status": "ok", "count": 1}
                },
            },
            "isError": False,
        },
    }

    fake_http = create_autospec(httpx.AsyncClient, instance=True)
    fake_http.post.return_value = fake_resp

    client = research_client.ResearchHostClient(
        base_url="http://127.0.0.1:8951",
        http_client=fake_http,
    )
    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, research_client=client, load_plugins=False)

    principal = _make_principal(user_id="ext-user-42")
    with _bind_principal(principal):
        is_err, res = await _call_tool(
            server,
            "research_search",
            {"query": "Blackwell", "ticker": "NVDA", "limit": 5},
        )

    assert is_err is False
    assert res["status"] == "ok"
    assert len(res["hits"]) == 1
    assert res["hits"][0]["doc_id"] == "wiki:nvda/overview.md"

    fake_http.post.assert_awaited_once()
    call_args, call_kwargs = fake_http.post.call_args
    assert call_args[0] == "http://127.0.0.1:8951/mcp/federated"
    assert call_kwargs["timeout"] == 25.0

    sent_headers = call_kwargs["headers"]
    assert sent_headers["Authorization"] == f"Bearer {host_token}"
    assert sent_headers["X-Dalton-Caller-Scope"] == "per-request"
    assert sent_headers["X-Dalton-Request-Timeout-Ms"] == "25000"

    caller_token = sent_headers["X-Dalton-Caller-Token"]
    verified = verify_caller_token(caller_token, admin_token=admin_secret)
    assert verified is not None
    assert verified["user"] == "ext-user-42"
    assert verified["tier"] == "internal"
    research_client.resolve_caller_tier.assert_awaited_once_with("ext-user-42")


@pytest.mark.asyncio
async def test_research_host_timeout_returns_structured_timeout_error(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """Upstream httpx.TimeoutException is converted to structured CallToolResult(isError=True)."""
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "test-admin-secret-timeout")
    fake_http = create_autospec(httpx.AsyncClient, instance=True)
    fake_http.post.side_effect = httpx.ReadTimeout("timed out")

    client = research_client.ResearchHostClient(
        base_url="http://127.0.0.1:8951",
        http_client=fake_http,
    )
    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, research_client=client, load_plugins=False)

    with _bind_principal(_make_principal()):
        is_err, res = await _call_tool(server, "research_search", {"query": "NVDA"})

    assert is_err is True
    assert res["error"] == "timeout"
    assert res["retryable"] is True


@pytest.mark.asyncio
async def test_research_host_refuses_anonymous_call_when_caller_token_unavailable_or_empty_user(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """ResearchHostClient fails closed with service_unavailable (no HTTP request) when caller identity cannot be signed."""
    fake_http = create_autospec(httpx.AsyncClient, instance=True)
    client = research_client.ResearchHostClient(
        base_url="http://127.0.0.1:8951",
        http_client=fake_http,
    )
    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, research_client=client, load_plugins=False)

    # 1. Missing admin signing secret -> sign_caller_token returns None -> service_unavailable, no request sent.
    monkeypatch.delenv("DALTON_BRIDGE_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("DALTON_RESEARCH_ADMIN_TOKEN", raising=False)
    with _bind_principal(_make_principal(user_id="ext-user-no-secret")):
        is_err, res = await _call_tool(server, "research_search", {"query": "NVDA"})
    assert is_err is True
    assert res["error"] == "service_unavailable"
    assert res["retryable"] is True
    fake_http.post.assert_not_awaited()

    # 2. Empty user_id -> service_unavailable, no request sent.
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "test-admin-secret-auth")
    with pytest.raises(guards.McpToolError) as exc_empty:
        await client.call_tool("federated", "search", {"query": "NVDA"}, user_id="   ")
    assert exc_empty.value.error == "service_unavailable"
    fake_http.post.assert_not_awaited()

    # 3. user_id with whitespace causes sign_caller_token to sanitize `user` claim to "" -> rejected, no request sent.
    with pytest.raises(guards.McpToolError) as exc_bad_user:
        await client.call_tool("federated", "search", {"query": "NVDA"}, user_id="bad user\n")
    assert exc_bad_user.value.error == "service_unavailable"
    fake_http.post.assert_not_awaited()

    # 4. Explicit stub returning a signed token whose payload has empty `user` -> rejected, no request sent.
    empty_user_tok = research_client.sign_caller_token(
        {"user": ""}, admin_token="test-admin-secret-auth"
    )
    assert empty_user_tok is not None
    mock_signer = create_autospec(
        research_client.sign_caller_token, return_value=empty_user_tok
    )
    monkeypatch.setattr(research_client, "sign_caller_token", mock_signer)
    with _bind_principal(_make_principal(user_id="ext-user-valid")):
        is_err2, res2 = await _call_tool(server, "research_search", {"query": "NVDA"})
    assert is_err2 is True
    assert res2["error"] == "service_unavailable"
    fake_http.post.assert_not_awaited()


# ---------------------------------------------------------------------------
# 3. Federated search partial success with slow source
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_federated_search_partial_success_when_slow_source_times_out(
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """When one federated source times out, fast hits succeed and partial_sources_timed_out lists the slow one."""
    mock_client = create_autospec(research_client.ResearchHostClient, instance=True)
    mock_client.call_tool.return_value = {
        "ok": True,
        "status": "partial",
        "results": [
            {
                "document_id": "wiki:nvda/datacenter.md",
                "source": "company-wiki",
                "title": "NVDA Datacenter Notes",
                "date": "2026-11-15",
                "snippet": "Fast source result",
                "rrf_score": 0.025,
            }
        ],
        "source_status": {
            "company-wiki": {"ok": True, "status": "ok", "count": 1},
            "slow-archive": {
                "ok": False,
                "status": "timeout",
                "count": 0,
                "reason": "slow-archive timed out after fanout grace",
            },
        },
    }

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, research_client=mock_client, load_plugins=False)

    with _bind_principal(_make_principal()):
        is_err, res = await _call_tool(
            server,
            "research_search",
            {"query": "datacenter", "source": "all", "limit": 10},
        )

    assert is_err is False
    assert res["status"] == "partial"
    assert res["partial_sources_timed_out"] == ["slow-archive"]
    assert len(res["hits"]) == 1
    assert res["hits"][0]["doc_id"] == "wiki:nvda/datacenter.md"
    assert res["hits"][0]["title"] == "NVDA Datacenter Notes"


# ---------------------------------------------------------------------------
# 4. External account paid full-text daily quota enforcement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_external_paid_read_daily_quota_blocks_after_limit(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """External accounts hitting the daily paid quota are blocked on research_read, fetch(lib:), and transcript_lookup(get)."""
    monkeypatch.setenv("DALTON_MCP_EXTERNAL_PAID_DOC_DAILY_LIMIT", "2")
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))

    mock_client = create_autospec(research_client.ResearchHostClient, instance=True)
    mock_client.call_tool.return_value = {
        "ok": True,
        "status": "ok",
        "title": "Sample Research Doc",
        "date": "2026-11-20",
        "content": "Full body content " * 20,
    }

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, research_client=mock_client, load_plugins=True)

    principal = _make_principal(user_id="ext-quota-user")
    with _bind_principal(principal):
        # 1st paid read (research_read) -> allowed
        err1, res1 = await _call_tool(
            server, "research_read", {"doc_id": "wiki:nvda/doc1.md"}
        )
        assert err1 is False
        assert res1["doc_id"] == "wiki:nvda/doc1.md"

        # 2nd paid read (transcript_lookup action="get") -> allowed
        err2, res2 = await _call_tool(
            server,
            "transcript_lookup",
            {"action": "get", "transcript_id": "doc-999"},
        )
        assert err2 is False
        assert res2["action"] == "get"

        # 3rd paid read (research_read) -> blocked by daily paid quota
        err3, res3 = await _call_tool(
            server, "research_read", {"doc_id": "wiki:nvda/doc2.md"}
        )
        assert err3 is True
        assert res3["error"] == "rate_limited"
        assert res3["retryable"] is False

        # 4th paid read via fetch("lib:...") -> also blocked by daily paid quota
        err4, res4 = await _call_tool(
            server, "fetch", {"id": "lib:wiki:nvda/doc3.md"}
        )
        assert err4 is True
        assert res4["error"] == "rate_limited"

        # Non-paid transcript list (kind="data") still succeeds even after paid quota is exhausted
        mock_client.call_tool.return_value = {
            "ok": True,
            "data": {"transcripts": [{"doc_id": "t-1", "title": "NVDA Q3 Call"}]},
        }
        err5, res5 = await _call_tool(
            server, "transcript_lookup", {"action": "list", "ticker": "NVDA"}
        )
        assert err5 is False
        assert res5["count"] == 1

    # Research host was called only for the 2 allowed paid reads + 1 data list call.
    assert mock_client.call_tool.await_count == 3


# ---------------------------------------------------------------------------
# 5. search / fetch strictly enforce caller visibility
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_and_fetch_only_return_caller_visible_content(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """External user search/fetch excludes company-internal items and denies unauthorized IDs."""
    ext_uid = "ext-user-1"
    other_uid = "internal-colleague-9"

    ws_mock = create_autospec(agent_tools.ws_db.get_workspaces_for_user)
    ws_mock.return_value = ([{"workspace_id": "ws-own", "name": "My NVDA WS"}], 1)
    monkeypatch.setattr(agent_tools.ws_db, "get_workspaces_for_user", ws_mock)

    pubs_mock = create_autospec(agent_tools.pub_db.list_publications)
    pubs_mock.return_value = [
        {
            "publication_id": "pub-own",
            "title": "NVDA Own Report",
            "ticker": "NVDA",
            "audit_summary": {"summary": "My thesis on NVDA"},
            "created_at": "2026-11-20T10:00:00Z",
        }
    ]
    monkeypatch.setattr(agent_tools.pub_db, "list_publications", pubs_mock)

    verdicts_mock = create_autospec(agent_tools.verdict_db.list_user_verdicts)
    verdicts_mock.return_value = [
        {
            "verdict_id": "v-own",
            "workspace_id": "ws-own",
            "ticker": "NVDA",
            "word": "Buy",
            "progress": "NVDA demand tracking ahead",
            "verdict_at": "2026-11-21T10:00:00Z",
        }
    ]
    monkeypatch.setattr(agent_tools.verdict_db, "list_user_verdicts", verdicts_mock)

    monitors_mock = create_autospec(agent_tools.monitor_service.list_monitors_for_user)
    monitors_mock.return_value = [
        {
            "monitor_id": "mon-pub",
            "slug": "nvda-public",
            "title": "NVDA Public Tracker",
            "visibility": "public",
            "owner_user_id": other_uid,
            "updated_at": "2026-11-19T10:00:00Z",
        },
        {
            "monitor_id": "mon-company",
            "slug": "nvda-internal",
            "title": "NVDA Internal Company Tracker",
            "visibility": "company",
            "owner_user_id": other_uid,
            "updated_at": "2026-11-22T10:00:00Z",
        },
    ]
    monkeypatch.setattr(agent_tools.monitor_service, "list_monitors_for_user", monitors_mock)

    shared_docs_mock = create_autospec(
        agent_tools.shared_documents.list_shared_documents_for_user
    )
    shared_docs_mock.return_value = [
        {
            "artifact_id": "doc-members",
            "artifact_code": "code-members",
            "title": "NVDA Members-Only Memo",
            "visibility": "members",
            "owner_user_id": other_uid,
            "updated_at": "2026-11-22T12:00:00Z",
        }
    ]
    monkeypatch.setattr(
        agent_tools.shared_documents,
        "list_shared_documents_for_user",
        shared_docs_mock,
    )

    mock_client = create_autospec(research_client.ResearchHostClient, instance=True)
    mock_client.call_tool.return_value = {
        "ok": True,
        "status": "ok",
        "results": [
            {
                "document_id": "wiki:nvda/supply.md",
                "source": "company-wiki",
                "title": "NVDA Supply Chain Wiki",
                "date": "2026-11-18",
                "snippet": "CoWoS capacity update",
            }
        ],
        "source_status": {"company-wiki": {"ok": True, "status": "ok", "count": 1}},
    }

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, research_client=mock_client, load_plugins=False)

    principal = _make_principal(user_id=ext_uid)
    with _bind_principal(principal):
        is_err, search_res = await _call_tool(server, "search", {"query": "NVDA"})

    assert is_err is False
    result_ids = [r["id"] for r in search_res["results"]]
    assert "pub:pub-own" in result_ids
    assert "verdict:v-own" in result_ids
    assert "mon:mon-pub" in result_ids
    assert "lib:wiki:nvda/supply.md" in result_ids
    # Company/members-only items owned by colleagues MUST NOT appear.
    assert "mon:mon-company" not in result_ids
    assert "doc:doc-members" not in result_ids
    for entry in search_res["results"]:
        assert set(entry.keys()) == {"id", "title", "url"}
        assert entry["url"].startswith("https://dalton.example.com/")

    # --- fetch permission checks ---
    get_pub_mock = create_autospec(agent_tools.pub_db.get_publication)

    async def _get_pub(pub_id: str) -> dict[str, Any] | None:
        if pub_id == "pub-own":
            return {
                "publication_id": "pub-own",
                "workspace_id": "ws-own",
                "user_id": ext_uid,
                "title": "NVDA Own Report",
                "ticker": "NVDA",
                "audit_summary": {"summary": "Summary"},
            }
        if pub_id == "pub-colleague":
            return {
                "publication_id": "pub-colleague",
                "workspace_id": "ws-colleague",
                "user_id": other_uid,
                "title": "Colleague Secret Report",
                "ticker": "NVDA",
            }
        return None

    get_pub_mock.side_effect = _get_pub
    monkeypatch.setattr(agent_tools.pub_db, "get_publication", get_pub_mock)

    ws_access_mock = create_autospec(agent_tools.require_workspace_access)

    async def _ws_access(ws_id: str, uid: str, **_kwargs: Any) -> dict[str, Any]:
        if ws_id == "ws-own" and uid == ext_uid:
            return {"workspace_id": ws_id, "user_id": uid}
        raise HTTPException(status_code=404, detail="not found")

    ws_access_mock.side_effect = _ws_access
    monkeypatch.setattr(agent_tools, "require_workspace_access", ws_access_mock)

    pub_text_mock = create_autospec(agent_tools._get_publication_text)
    pub_text_mock.return_value = "## Thesis\n\nLong NVDA."
    monkeypatch.setattr(agent_tools, "_get_publication_text", pub_text_mock)

    now = datetime.now(timezone.utc)
    company_mon = MonitorRecord(
        monitor_id="mon-company",
        slug="nvda-internal",
        artifact_id="art-company",
        owner_user_id=other_uid,
        title="Internal Company Tracker",
        category="tech",
        sort_order=0,
        visibility="company",
        published_seq=1,
        keep_updated=False,
        source_kind="workspace",
        source_ref=None,
        acl_revision=1,
        created_at=now,
        updated_at=now,
        artifact_code="code-nvda-internal",
        workspace_id=str(uuid4()),
        entry_path="index.md",
        owner_name="Owner",
        owner_email="owner@example.com",
        member_user_ids=(),
    )
    get_mon_mock = create_autospec(agent_tools.monitor_db.get_monitor_by_id)
    get_mon_mock.return_value = company_mon
    monkeypatch.setattr(agent_tools.monitor_db, "get_monitor_by_id", get_mon_mock)

    can_view_mock = create_autospec(agent_tools.can_view_monitor)
    can_view_mock.return_value = False
    monkeypatch.setattr(agent_tools, "can_view_monitor", can_view_mock)

    with _bind_principal(principal):
        # Own publication -> allowed
        err_own, res_own = await _call_tool(server, "fetch", {"id": "pub:pub-own"})
        assert err_own is False
        assert res_own["id"] == "pub:pub-own"
        assert res_own["title"] == "NVDA Own Report"
        assert "Long NVDA." in res_own["text"]
        assert res_own["url"].startswith("https://dalton.example.com/")

        # Colleague publication -> blocked with not_found
        err_other, res_other = await _call_tool(
            server, "fetch", {"id": "pub:pub-colleague"}
        )
        assert err_other is True
        assert res_other["error"] == "not_found"

        # Company-internal monitor -> blocked with not_found
        err_mon, res_mon = await _call_tool(
            server, "fetch", {"id": "mon:mon-company"}
        )
        assert err_mon is True
        assert res_mon["error"] == "not_found"

    # Workspace file fetch isolation + research library fetch
    ws_file_mock = create_autospec(agent_tools.workspace_files_crud.read_workspace_file)
    ws_file_mock.return_value = {"path": "notes/thesis.md", "content": "# NVDA Thesis"}
    monkeypatch.setattr(
        agent_tools.workspace_files_crud, "read_workspace_file", ws_file_mock
    )
    mock_client.call_tool.return_value = {
        "ok": True,
        "title": "NVDA Supply Chain Wiki",
        "date": "2026-11-18",
        "content": "CoWoS capacity ramp details.",
    }
    with _bind_principal(principal):
        err_ws_own, res_ws_own = await _call_tool(
            server, "fetch", {"id": "ws:ws-own:notes/thesis.md"}
        )
        assert err_ws_own is False
        assert res_ws_own["id"] == "ws:ws-own:notes/thesis.md"
        assert "NVDA Thesis" in res_ws_own["text"]

        err_ws_other, res_ws_other = await _call_tool(
            server, "fetch", {"id": "ws:ws-colleague:secret.md"}
        )
        assert err_ws_other is True
        assert res_ws_other["error"] == "not_found"

        err_lib, res_lib = await _call_tool(
            server, "fetch", {"id": "lib:wiki:nvda/supply.md"}
        )
        assert err_lib is False
        assert res_lib["id"] == "lib:wiki:nvda/supply.md"
        assert "CoWoS capacity ramp details." in res_lib["text"]
        assert res_lib["metadata"]["source"] == "wiki"

    # Search degrades gracefully when research host raises timeout
    mock_client.call_tool.side_effect = guards.McpToolError(
        "timeout", "研究库查询超时", retryable=True
    )
    with _bind_principal(principal):
        err_partial_search, res_partial_search = await _call_tool(
            server, "search", {"query": "NVDA"}
        )
        assert err_partial_search is False
        partial_ids = [r["id"] for r in res_partial_search["results"]]
        assert "pub:pub-own" in partial_ids
        assert "mon:mon-company" not in partial_ids


# ---------------------------------------------------------------------------
# 6. In-process core tools & Everflow plugin connector routing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_in_process_market_financials_sec_macro_and_plugin_connectors(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """In-process core tools work without sandboxes; plugin tools route to research host connectors."""
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))

    # Mock in-process market data
    quote_mock = create_autospec(market_impl.fetch_quote)
    quote_mock.return_value = (
        "NVDA $140.00",
        {
            "type": "quote",
            "quotes": [{"symbol": "NVDA", "name": "NVIDIA", "price": 140.0, "currency": "USD"}],
            "as_of": "2026-12-03T10:00:00Z",
            "all_realtime": True,
        },
    )
    monkeypatch.setattr(market_impl, "fetch_quote", quote_mock)

    overview_mock = create_autospec(market_impl.fetch_company_overview_data)
    overview_mock.return_value = {
        "type": "company_overview",
        "symbol": "NVDA",
        "profile": {"currency": "USD", "sector": "Technology"},
    }
    monkeypatch.setattr(market_impl, "fetch_company_overview_data", overview_mock)

    company_mock = create_autospec(sec_edgar.company)
    company_mock.return_value = sec_edgar.Company(
        symbol="NVDA",
        name="NVIDIA CORP",
        cik=1045810,
        rows=lambda _f, _h: [],
        filings=[
            {
                "form": "10-K",
                "filing_date": "2026-02-26",
                "report_date": "2026-01-25",
                "accession_number": "0001045810-26-000010",
            }
        ],
    )
    monkeypatch.setattr(sec_edgar, "company", company_mock)

    mock_client = create_autospec(research_client.ResearchHostClient, instance=True)

    async def _route_call(
        connector_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        user_id: str | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        if connector_id == "estimates":
            return {
                "ok": True,
                "currency": "USD",
                "consensus_rows": [{"period": "FY27", "eps": 4.5, "revenue": 200e9}],
                "retrieved_at": "2026-12-03T10:00:00Z",
            }
        if connector_id == "cnhk":
            return {
                "ok": True,
                "filings": [{"title": "Tencent Q3 Results", "date": "2026-11-15"}],
            }
        return {"ok": True, "results": []}

    mock_client.call_tool.side_effect = _route_call

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, research_client=mock_client, load_plugins=True)

    with _bind_principal(_make_principal(user_id="ext-user-7")):
        err_q, res_q = await _call_tool(
            server, "get_market_data", {"action": "quote", "symbols": ["NVDA"]}
        )
        assert err_q is False
        assert res_q["quotes"][0]["symbol"] == "NVDA"

        err_f, res_f = await _call_tool(
            server, "get_financials", {"symbol": "NVDA", "statement": "overview"}
        )
        assert err_f is False
        assert res_f["symbol"] == "NVDA"
        assert res_f["currency"] == "USD"

        err_s, res_s = await _call_tool(
            server, "sec_filings", {"action": "list", "symbol": "NVDA"}
        )
        assert err_s is False
        assert res_s["filings"][0]["form"] == "10-K"

        err_m, res_m = await _call_tool(
            server, "get_macro_data", {"action": "catalog"}
        )
        assert err_m is False
        assert "DGS10" in res_m["series"]

        err_e, res_e = await _call_tool(
            server, "get_consensus_estimates", {"symbol": "NVDA"}
        )
        assert err_e is False
        assert res_e["consensus_rows"][0]["period"] == "FY27"

        err_c, res_c = await _call_tool(
            server,
            "cnhk_filings",
            {"action": "search", "symbol_or_code": "700.HK", "market": "HK"},
        )
        assert err_c is False
        assert res_c["symbol_or_code"] == "00700"
        assert res_c["count"] == 1

    # Verify caller identity was passed through to both plugin connectors.
    called_routes = [
        (call.args[0], call.args[1], call.kwargs.get("user_id"))
        for call in mock_client.call_tool.call_args_list
    ]
    assert ("estimates", "consensus", "ext-user-7") in called_routes
    assert ("cnhk", "filings", "ext-user-7") in called_routes


# ---------------------------------------------------------------------------
# 7. Round-2 review fixes: cnhk_filings quota guard, fetch dual quotas,
#    real research-host payload parsing, search/fetch parity, upstream
#    timeout budgets & bounded executor, and JSON-cap schema preservation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cnhk_filings_read_rejects_foreign_prefixes_and_roundtrips_real_listing(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """cnhk_filings(read) rejects foreign prefixes, never calls ask/federated, and round-trips real listing doc_ids."""
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))

    real_listing_payload = {
        "ok": True,
        "filings": [
            {
                "index": 1,
                "title": "腾讯控股 2026年第三季度业绩公告",
                "date": "2026-11-12",
                "pdf_link": "https://www.hkexnews.hk/listedco/listconews/sehk/2026/1112/00700_q3.pdf",
            },
            {
                "index": 2,
                "title": "翌日披露报表",
                "date": "2026-11-12",
                "pdf_link": "https://www.hkexnews.hk/listedco/listconews/sehk/2026/1112/00700_nd.pdf",
            },
        ],
    }

    mock_client = create_autospec(research_client.ResearchHostClient, instance=True)
    mock_client.call_tool.return_value = real_listing_payload

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, research_client=mock_client, load_plugins=True)

    with _bind_principal(_make_principal(user_id="ext-cnhk-guard")):
        for bad_id in ("wiki:42", "alphaengine:ae-999", "mail:100", "cnhk:"):
            is_err, res = await _call_tool(
                server, "cnhk_filings", {"action": "read", "doc_id": bad_id}
            )
            assert is_err is True, f"expected rejection for {bad_id}"
            assert res["error"] == "invalid_argument"

        # Foreign prefixes must never invoke any research-host call.
        mock_client.call_tool.assert_not_awaited()

        # Real search -> read round-trip on the exact same filing (no `ask` call).
        err_s, res_s = await _call_tool(
            server,
            "cnhk_filings",
            {"action": "search", "symbol_or_code": "700.HK", "market": "HK"},
        )
        assert err_s is False
        assert res_s["count"] == 2
        target_filing = res_s["filings"][0]
        assert target_filing["doc_id"].startswith("cnhk:00700:2026-11-12:")

        err_r, res_r = await _call_tool(
            server,
            "cnhk_filings",
            {"action": "read", "doc_id": target_filing["doc_id"]},
        )
        assert err_r is False
        assert res_r["action"] == "read"
        assert res_r["doc_id"] == target_filing["doc_id"]
        assert res_r["title"] == "腾讯控股 2026年第三季度业绩公告"
        assert res_r["date"] == "2026-11-12"
        assert (
            res_r["pdf_link"]
            == "https://www.hkexnews.hk/listedco/listconews/sehk/2026/1112/00700_q3.pdf"
        )
        assert res_r["full_text_supported"] is False
        assert "暂不支持全文" in res_r["message"]
        assert "content_slice" not in res_r

        # Unknown doc_id must fail cleanly (never return success with empty content_slice).
        err_nf, res_nf = await _call_tool(
            server,
            "cnhk_filings",
            {"action": "read", "doc_id": "cnhk:00700:2026-11-12:000000000000"},
        )
        assert err_nf is True
        assert res_nf["error"] == "not_found"

    # Every research-host call went to cnhk/filings; cnhk/ask was never invoked.
    assert mock_client.call_tool.await_count == 3
    for call in mock_client.call_tool.call_args_list:
        assert call.args[0] == "cnhk"
        assert call.args[1] == "filings"


@pytest.mark.asyncio
async def test_fetch_enforces_independent_data_and_paid_daily_quotas_for_same_external_user(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """fetch uses kind='data' for pub/verdict/mon/doc/ws and kind='paid' for lib:, with separate daily quotas."""
    monkeypatch.setitem(guards._DATA_PER_DAY, "external", 2)
    monkeypatch.setenv("DALTON_MCP_EXTERNAL_PAID_DOC_DAILY_LIMIT", "1")

    get_pub_mock = create_autospec(
        agent_tools.pub_db.get_publication,
        return_value={
            "publication_id": "pub-1",
            "workspace_id": "ws-1",
            "user_id": "ext-dual-quota",
            "title": "NVDA Report",
            "ticker": "NVDA",
            "audit_summary": {"summary": "Summary"},
        },
    )
    ws_access_mock = create_autospec(
        agent_tools.require_workspace_access,
        return_value={"workspace_id": "ws-1", "user_id": "ext-dual-quota"},
    )
    pub_text_mock = create_autospec(
        agent_tools._get_publication_text, return_value="Report text."
    )
    ws_file_mock = create_autospec(
        agent_tools.workspace_files_crud.read_workspace_file,
        return_value={"path": "notes.md", "content": "Workspace file text."},
    )
    monkeypatch.setattr(agent_tools.pub_db, "get_publication", get_pub_mock)
    monkeypatch.setattr(agent_tools, "require_workspace_access", ws_access_mock)
    monkeypatch.setattr(agent_tools, "_get_publication_text", pub_text_mock)
    monkeypatch.setattr(
        agent_tools.workspace_files_crud, "read_workspace_file", ws_file_mock
    )

    mock_client = create_autospec(research_client.ResearchHostClient, instance=True)
    mock_client.call_tool.return_value = {
        "ok": True,
        "status": "ok",
        "document": {
            "document_id": "wiki:42",
            "source": "company-wiki",
            "title": "Wiki Note",
            "date": "2026-11-20",
            "content": "Wiki body.",
            "offset": 0,
            "next_offset": None,
            "total_chars": 10,
            "truncated": False,
        },
    }

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, research_client=mock_client, load_plugins=False)

    principal = _make_principal(user_id="ext-dual-quota")
    with _bind_principal(principal):
        # 1st & 2nd data fetches (pub: and ws:) consume daily data quota (2/2).
        e1, _ = await _call_tool(server, "fetch", {"id": "pub:pub-1"})
        e2, _ = await _call_tool(server, "fetch", {"id": "ws:ws-1:notes.md"})
        assert e1 is False
        assert e2 is False

        # 3rd data fetch is blocked by daily data quota.
        e3, r3 = await _call_tool(server, "fetch", {"id": "pub:pub-1"})
        assert e3 is True
        assert r3["error"] == "rate_limited"
        assert r3["retryable"] is False

        # Meanwhile paid fetch (lib:) still has its own 1/day quota and succeeds!
        e4, r4 = await _call_tool(server, "fetch", {"id": "lib:wiki:42"})
        assert e4 is False
        assert r4["text"] == "Wiki body."

        # 2nd paid fetch hits daily paid quota independently.
        e5, r5 = await _call_tool(server, "fetch", {"id": "lib:wiki:42"})
        assert e5 is True
        assert r5["error"] == "rate_limited"
        assert r5["retryable"] is False


@pytest.mark.asyncio
async def test_real_research_host_read_payloads_and_pagination_not_double_sliced(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """Wiki (`document`) and AlphaEngine (`data.structuredContent`) paged responses are parsed accurately without double-slicing."""
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))

    mock_client = create_autospec(research_client.ResearchHostClient, instance=True)

    async def _real_host_responses(
        connector_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        user_id: str,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        del user_id, timeout_s
        params = arguments.get("params") or {}
        offset = int(params.get("offset") or 0)
        if connector_id == "federated" and tool_name == "read":
            # Exact shape from src/dalton/research_host/wiki_store.py:957-965
            if offset == 1000:
                return {
                    "_sources": [],
                    "ok": True,
                    "status": "ok",
                    "document": {
                        "document_id": "wiki:42",
                        "source": "company-wiki",
                        "title": "NVDA Architecture Wiki",
                        "date": "2026-11-12",
                        "company": "NVDA",
                        "tags": ["gpu", "ai"],
                        "content": "WIKI_PAGE_TWO_BODY",
                        "offset": 1000,
                        "next_offset": 2000,
                        "total_chars": 2500,
                        "truncated": True,
                    },
                    "warnings": [],
                }
            return {
                "_sources": [],
                "ok": True,
                "status": "ok",
                "document": {
                    "document_id": "wiki:42",
                    "source": "company-wiki",
                    "title": "NVDA Architecture Wiki",
                    "date": "2026-11-12",
                    "content": "WIKI_FINAL_TAIL",
                    "offset": 2000,
                    "next_offset": None,
                    "total_chars": 2500,
                    "truncated": False,
                },
                "warnings": [],
            }
        if connector_id == "alphaengine" and tool_name == "get_document":
            # Exact shape from host_connectors/alphaengine.py:1097-1102 + server.mjs:1851-1863
            if offset == 5000:
                return {
                    "ok": True,
                    "status": "ok",
                    "operation": "get_document",
                    "first_open": False,
                    "data": {
                        "structuredContent": {
                            "metadata": {
                                "doc_id": "ae-999",
                                "title": "NVDA Q3 FY26 Earnings Call",
                                "publish_time": "2026-11-20T21:00:00Z",
                            },
                            "content_field": "auto",
                            "content_chars": 12000,
                            "offset": 5000,
                            "returned_chars": 16,
                            "text": "TRANSCRIPT_PAGE2",
                            "next_offset": 10000,
                            "complete": False,
                        }
                    },
                }
            return {
                "ok": True,
                "status": "ok",
                "operation": "get_document",
                "data": {
                    "structuredContent": {
                        "metadata": {
                            "doc_id": "ae-999",
                            "title": "NVDA Q3 FY26 Earnings Call",
                            "publish_time": "2026-11-20T21:00:00Z",
                        },
                        "content_chars": 12000,
                        "offset": 10000,
                        "returned_chars": 15,
                        "text": "TRANSCRIPT_TAIL",
                        "next_offset": None,
                        "complete": False,
                    }
                },
            }
        return {"ok": False, "status": "not_found"}

    mock_client.call_tool.side_effect = _real_host_responses

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, research_client=mock_client, load_plugins=True)

    with _bind_principal(_make_principal(user_id="ext-real-payload")):
        # Wiki middle page (offset=1000) -> NOT double-sliced to ""
        e_w1, w1 = await _call_tool(
            server,
            "research_read",
            {"doc_id": "wiki:42", "offset_chars": 1000, "max_chars": 1000},
        )
        assert e_w1 is False
        assert w1["title"] == "NVDA Architecture Wiki"
        assert w1["source"] == "company-wiki"
        assert w1["date"] == "2026-11-12"
        assert w1["content_slice"] == "WIKI_PAGE_TWO_BODY"
        assert w1["offset_chars"] == 1000
        assert w1["next_offset_chars"] == 2000
        assert w1["truncated"] is True

        # Wiki last page (offset=2000)
        e_w2, w2 = await _call_tool(
            server,
            "research_read",
            {"doc_id": "wiki:42", "offset_chars": 2000, "max_chars": 1000},
        )
        assert e_w2 is False
        assert w2["content_slice"] == "WIKI_FINAL_TAIL"
        assert w2["offset_chars"] == 2000
        assert w2["next_offset_chars"] is None
        assert w2["truncated"] is False

        # AlphaEngine transcript middle page (offset=5000) -> extracts data.structuredContent + metadata
        e_t1, t1 = await _call_tool(
            server,
            "transcript_lookup",
            {
                "action": "get",
                "transcript_id": "ae-999",
                "offset_chars": 5000,
                "max_chars": 5000,
            },
        )
        assert e_t1 is False
        assert t1["title"] == "NVDA Q3 FY26 Earnings Call"
        assert t1["publish_time"] == "2026-11-20T21:00:00Z"
        assert t1["content_slice"] == "TRANSCRIPT_PAGE2"
        assert t1["offset_chars"] == 5000
        assert t1["next_offset_chars"] == 10000
        assert t1["truncated"] is True

        # AlphaEngine transcript last page (offset=10000, complete=False, next_offset=None)
        e_t2, t2 = await _call_tool(
            server,
            "transcript_lookup",
            {
                "action": "get",
                "transcript_id": "ae-999",
                "offset_chars": 10000,
                "max_chars": 5000,
            },
        )
        assert e_t2 is False
        assert t2["content_slice"] == "TRANSCRIPT_TAIL"
        assert t2["offset_chars"] == 10000
        assert t2["next_offset_chars"] is None
        assert t2["truncated"] is False


@pytest.mark.asyncio
async def test_search_only_returns_fetchable_library_ids_and_fetch_reads_legacy_shared_doc(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """search filters out non-fetchable library IDs and fetch reads legacy non-HTML shared docs via web resolver."""
    uid = "ext-parity-user"
    now = datetime.now(timezone.utc)
    legacy_art_id = str(uuid4())
    legacy_mon = MonitorRecord(
        monitor_id=str(uuid4()),
        slug="nvda-legacy-memo",
        artifact_id=legacy_art_id,
        owner_user_id=uid,
        title="NVDA Legacy Shared Memo",
        category="tech",
        sort_order=0,
        visibility="public",
        published_seq=3,
        keep_updated=False,
        source_kind="workspace",
        source_ref=None,
        acl_revision=1,
        created_at=now,
        updated_at=now,
        artifact_code="legacy-code-1",
        workspace_id=str(uuid4()),
        entry_path="notes/memo.md",
        owner_name="Owner",
        owner_email="owner@example.com",
        member_user_ids=(),
    )

    # Mock list_visible_reports_and_cards dependencies (returns the legacy shared doc)
    monkeypatch.setattr(
        agent_tools.ws_db,
        "get_workspaces_for_user",
        create_autospec(agent_tools.ws_db.get_workspaces_for_user, return_value=([], 0)),
    )
    monkeypatch.setattr(
        agent_tools.verdict_db,
        "list_user_verdicts",
        create_autospec(agent_tools.verdict_db.list_user_verdicts, return_value=[]),
    )
    monkeypatch.setattr(
        agent_tools.monitor_service,
        "list_monitors_for_user",
        create_autospec(agent_tools.monitor_service.list_monitors_for_user, return_value=[]),
    )
    monkeypatch.setattr(
        agent_tools.shared_documents,
        "list_shared_documents_for_user",
        create_autospec(
            agent_tools.shared_documents.list_shared_documents_for_user,
            return_value=[
                {
                    "doc_id": legacy_mon.monitor_id,
                    "artifact_id": legacy_art_id,
                    "artifact_code": legacy_mon.artifact_code,
                    "title": legacy_mon.title,
                    "entry_path": legacy_mon.entry_path,
                    "visibility": "public",
                    "owner_user_id": uid,
                    "updated_at": now.isoformat(),
                }
            ],
        ),
    )
    # New table has no row -> web resolver falls back to legacy non-HTML monitor!
    monkeypatch.setattr(
        agent_tools.shared_documents,
        "get_shared_document_by_artifact_id",
        create_autospec(
            agent_tools.shared_documents.get_shared_document_by_artifact_id,
            return_value=None,
        ),
    )
    monkeypatch.setattr(
        agent_tools.shared_documents.monitor_db,
        "get_monitor_by_artifact_id",
        create_autospec(
            agent_tools.shared_documents.monitor_db.get_monitor_by_artifact_id,
            return_value=legacy_mon,
        ),
    )
    monkeypatch.setattr(
        agent_tools,
        "_read_artifact_entry_text",
        create_autospec(
            agent_tools._read_artifact_entry_text,
            return_value="# Legacy Memo\n\nStill readable via fetch.",
        ),
    )

    mock_client = create_autospec(research_client.ResearchHostClient, instance=True)
    mock_client.call_tool.return_value = {
        "ok": True,
        "status": "ok",
        "results": [
            {
                "document_id": "wiki:nvda-1",
                "source": "company-wiki",
                "title": "Readable Wiki Doc",
            },
            {
                "document_id": "image:99",
                "source": "company-wiki",
                "title": "Non-text Image Hit",
            },
            {
                "document_id": "alphaengine:ae-777",
                "source": "alphaengine",
                "title": "Unreadable In Federated Read",
            },
        ],
        "alphaengine": {
            "ok": True,
            "status": "ok",
            "results": [{"doc_id": "ae-888", "title": "Top-level AE Block Hit"}],
        },
        "guidepoint": {
            "ok": True,
            "status": "ok",
            "results": [{"id": "library_ts:gp-1", "title": "Top-level GP Block Hit"}],
        },
        "source_status": {
            "company-wiki": {"ok": True, "status": "ok", "count": 2},
            "alphaengine": {"ok": True, "status": "ok", "count": 1},
            "guidepoint": {"ok": True, "status": "ok", "count": 1},
        },
    }

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, research_client=mock_client, load_plugins=False)

    with _bind_principal(_make_principal(user_id=uid)):
        e_s, s_res = await _call_tool(server, "search", {"query": "NVDA"})
        assert e_s is False
        ids = [r["id"] for r in s_res["results"]]
        assert f"doc:{legacy_art_id}" in ids
        assert "lib:wiki:nvda-1" in ids
        # Non-fetchable library IDs MUST NOT be emitted by search.
        assert "lib:image:99" not in ids
        assert "lib:alphaengine:ae-777" not in ids
        assert "lib:alphaengine:ae-888" not in ids
        assert "lib:library_ts:gp-1" not in ids

        # Legacy shared doc found by search MUST be readable by fetch!
        e_f, f_res = await _call_tool(server, "fetch", {"id": f"doc:{legacy_art_id}"})
        assert e_f is False
        assert f_res["id"] == f"doc:{legacy_art_id}"
        assert f_res["title"] == "NVDA Legacy Shared Memo"
        assert "Still readable via fetch." in f_res["text"]


@pytest.mark.asyncio
async def test_sec_xbrl_and_treasury_enforce_remaining_deadlines_in_bounded_executor(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """SEC XBRL and Treasury pagination honor remaining-time budgets and run on the bounded blocking executor."""
    import threading
    import time as _time

    from plugins.dalton_macro import dalton_macro_mcp_server as macro_mod
    from plugins.dalton_sec import dalton_sec_mcp_server as sec_mod

    monkeypatch.setattr(data_tools, "_BLOCKING_IO_TIMEOUT_SECONDS", 0.5)

    # 1. SEC XBRL: runs on dedicated bounded executor and passes remaining timeout <= 0.5s.
    seen_threads: list[str] = []
    seen_timeouts: list[float] = []

    def _fake_resolve(ticker_or_cik: str, *, timeout: float | None = None) -> tuple[str, str]:
        seen_threads.append(threading.current_thread().name)
        assert timeout is not None and 0 < timeout <= 0.5
        seen_timeouts.append(timeout)
        _time.sleep(0.05)
        return ("0001045810", "NVIDIA CORP")

    def _fake_facts(cik10: str, *, timeout: float | None = None) -> dict[str, Any]:
        seen_threads.append(threading.current_thread().name)
        assert timeout is not None and 0 < timeout < seen_timeouts[0]
        seen_timeouts.append(timeout)
        raise TimeoutError("SEC facts timed out within remaining budget")

    sub_mock = create_autospec(sec_mod.fetch_submissions)
    monkeypatch.setattr(sec_mod, "resolve_cik", create_autospec(sec_mod.resolve_cik, side_effect=_fake_resolve))
    monkeypatch.setattr(sec_mod, "fetch_company_facts", create_autospec(sec_mod.fetch_company_facts, side_effect=_fake_facts))
    monkeypatch.setattr(sec_mod, "fetch_submissions", sub_mock)

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, load_plugins=False)

    with _bind_principal(_make_principal(user_id="ext-deadline-user")):
        e_sec, r_sec = await _call_tool(
            server, "sec_filings", {"action": "xbrl_facts", "symbol": "NVDA"}
        )

    assert e_sec is True
    assert r_sec["error"] == "timeout"
    assert all(name.startswith("dalton-mcp-blocking") for name in seen_threads)
    sub_mock.assert_not_called()

    # 2. Treasury pagination loop shares one total deadline and stops before page 2 once expired.
    pages_requested: list[str] = []

    def _slow_treasury_http(
        url: str, *, timeout: float = 25.0, deadline: float | None = None
    ) -> str:
        pages_requested.append(url)
        assert 0 < timeout <= 0.5
        assert deadline is not None
        _time.sleep(0.6)  # Exceeds the 0.5s total budget during page 1
        return json.dumps(
            {
                "data": [
                    {
                        "record_date": "2026-11-01",
                        "account_type": "Treasury General Account (TGA) Closing Balance",
                        "open_today_bal": "800000",
                    }
                ],
                "meta": {"total-pages": 5},
            }
        )

    monkeypatch.setattr(
        macro_mod,
        "_http_get_text",
        create_autospec(macro_mod._http_get_text, side_effect=_slow_treasury_http),
    )
    # Re-bind default fetch argument via monkeypatch wrapper so fetch_treasury_data uses patched _http_get_text.
    orig_fetch_treasury = macro_mod.fetch_treasury_data

    def _wrapped_treasury(*args: Any, **kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("fetch", macro_mod._http_get_text)
        return orig_fetch_treasury(*args, **kwargs)

    monkeypatch.setattr(
        macro_mod,
        "fetch_treasury_data",
        create_autospec(orig_fetch_treasury, side_effect=_wrapped_treasury),
    )

    with _bind_principal(_make_principal(user_id="ext-deadline-user")):
        e_tr, r_tr = await _call_tool(
            server,
            "get_macro_data",
            {"action": "series", "series_id": "tga", "start_date": "2026-11-01"},
        )

    assert e_tr is True
    assert r_tr["error"] == "timeout"
    # Pagination loop MUST stop before requesting page 2 once the total deadline elapsed.
    assert len(pages_requested) == 1


def test_enforce_response_cap_bounds_final_json_length_and_preserves_schema() -> None:
    """_enforce_response_cap bounds final indented MCP JSON strictly <= MAX_RESPONSE_CHARS and preserves schemas without `preview`."""
    # 1. Oversized `rows` containing heavy JSON escaping (quotes & backslashes)
    heavy_rows_payload = {
        "action": "daily_bars",
        "symbol": "NVDA",
        "rows": [
            {"date": f"2026-01-{i % 28 + 1:02d}", "note": ('"\\' * 300)}
            for i in range(60)
        ],
        "count": 60,
    }
    capped_rows, rows_len = guards._enforce_response_cap(heavy_rows_payload)
    serialized_rows = guards._serialize_mcp_json(capped_rows)
    assert len(serialized_rows) == rows_len <= guards.MAX_RESPONSE_CHARS
    assert "preview" not in capped_rows
    assert capped_rows["symbol"] == "NVDA"
    assert isinstance(capped_rows["rows"], list)
    assert 0 < len(capped_rows["rows"]) < 60
    assert capped_rows["count"] == len(capped_rows["rows"])
    assert capped_rows["truncated"] is True

    # 2. Oversized `hits` (research_search)
    heavy_hits_payload = {
        "source": "all",
        "status": "ok",
        "hits": [
            {"doc_id": f"wiki:{i}", "title": "T" * 100, "snippet": "S" * 800}
            for i in range(60)
        ],
        "partial_sources_timed_out": [],
    }
    capped_hits, hits_len = guards._enforce_response_cap(heavy_hits_payload)
    assert len(guards._serialize_mcp_json(capped_hits)) == hits_len <= guards.MAX_RESPONSE_CHARS
    assert "preview" not in capped_hits
    assert isinstance(capped_hits["hits"], list) and 0 < len(capped_hits["hits"]) < 60
    assert capped_hits["truncated"] is True

    # 3. Oversized `results` (standard search)
    heavy_results_payload = {
        "results": [
            {"id": f"lib:wiki:{i}", "title": "Title " + ('"' * 400), "url": "https://dalton.example.com/x"}
            for i in range(50)
        ]
    }
    capped_res, res_len = guards._enforce_response_cap(heavy_results_payload)
    assert len(guards._serialize_mcp_json(capped_res)) == res_len <= guards.MAX_RESPONSE_CHARS
    assert "preview" not in capped_res
    assert isinstance(capped_res["results"], list) and 0 < len(capped_res["results"]) < 50
    assert capped_res["truncated"] is True

    # 4. Text field full of quotes whose escaped JSON length is 2x its Python length
    escaped_text_payload = {"content_slice": '"' * 20_000, "offset_chars": 0}
    capped_txt, txt_len = guards._enforce_response_cap(escaped_text_payload)
    assert len(guards._serialize_mcp_json(capped_txt)) == txt_len <= guards.MAX_RESPONSE_CHARS
    assert "preview" not in capped_txt
    assert "content_slice" in capped_txt
    assert capped_txt["truncated"] is True
    assert capped_txt["next_offset_chars"] == len(capped_txt["content_slice"])


# ---------------------------------------------------------------------------
# 8. Round-3 review fixes: MCP text-block length cap, TOC-before-body order,
#    ascending time-series tail preservation, end-to-end HTTP read deadlines,
#    yield_curve partial/timeout reporting, and core/plugin prefix separation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_text_block_respects_cap_and_300_heading_report_paginates(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """First screen of a 300-heading report shrinks TOC first, keeps non-empty body, fits MCP text block <= 24k, and advances pagination."""
    uid = "ext-report-300"
    sections = [
        f"## Section {i:03d}: Detailed Analysis Heading About Semiconductor Supply Chain {i:03d}\n\n"
        f"Body paragraph for section {i:03d} with concrete metrics and commentary.\n"
        for i in range(1, 301)
    ]
    full_report = "\n".join(sections)
    assert len(full_report) > 25_000

    monkeypatch.setattr(
        agent_tools.pub_db,
        "get_publication",
        create_autospec(
            agent_tools.pub_db.get_publication,
            return_value={
                "publication_id": "pub-300",
                "workspace_id": "ws-300",
                "user_id": uid,
                "title": "300-Section Deep Dive",
                "ticker": "NVDA",
                "audit_summary": {"summary": "Executive summary."},
            },
        ),
    )
    monkeypatch.setattr(
        agent_tools,
        "require_workspace_access",
        create_autospec(
            agent_tools.require_workspace_access,
            return_value={"workspace_id": "ws-300", "user_id": uid},
        ),
    )
    monkeypatch.setattr(
        agent_tools,
        "_get_publication_text",
        create_autospec(agent_tools._get_publication_text, return_value=full_report),
    )

    server = MCPServer(name="test-dalton")
    agent_tools.register_agent_tools(server)

    with _bind_principal(_make_principal(user_id=uid)):
        raw_p1 = await server.call_tool(
            "read_report_or_card",
            {"item_id": "pub:pub-300", "offset_chars": 0, "max_chars": 16_000},
        )
        assert isinstance(raw_p1, CallToolResult)
        assert raw_p1.is_error is False
        text_p1 = raw_p1.content[0].text  # type: ignore[union-attr]
        assert len(text_p1) <= guards.MAX_RESPONSE_CHARS

        page1 = raw_p1.structured_content
        assert isinstance(page1, dict)
        assert page1["truncated"] is True
        assert len(page1["toc"]) < 300
        assert len(page1["content_slice"]) > 0
        assert isinstance(page1["next_offset_chars"], int)
        assert page1["next_offset_chars"] > 0

        raw_p2 = await server.call_tool(
            "read_report_or_card",
            {
                "item_id": "pub:pub-300",
                "offset_chars": page1["next_offset_chars"],
                "max_chars": 16_000,
            },
        )
        assert isinstance(raw_p2, CallToolResult)
        assert raw_p2.is_error is False
        text_p2 = raw_p2.content[0].text  # type: ignore[union-attr]
        assert len(text_p2) <= guards.MAX_RESPONSE_CHARS

        page2 = raw_p2.structured_content
        assert isinstance(page2, dict)
        assert page2["offset_chars"] == page1["next_offset_chars"]
        assert len(page2["content_slice"]) > 0
        assert (page1["content_slice"] + page2["content_slice"]) == full_report[
            : len(page1["content_slice"]) + len(page2["content_slice"])
        ]


@pytest.mark.asyncio
async def test_ascending_time_series_truncation_keeps_newest_rows_and_mcp_text_cap(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """Ascending macro & daily-bar time series retain the newest observations in ascending order within MCP text cap."""
    from datetime import date, timedelta

    from plugins.dalton_macro import dalton_macro_mcp_server as macro_mod

    start_d = date(2025, 4, 1)
    tga_rows = [
        {
            "observation_date": (start_d + timedelta(days=i)).isoformat(),
            "value": f"{800000 + i}",
            "unit": "USD million",
            "account_type": "Treasury General Account (TGA) Closing Balance",
            "value_field": "open_today_bal",
        }
        for i in range(240)
    ]
    latest_date = tga_rows[-1]["observation_date"]

    monkeypatch.setattr(
        macro_mod,
        "fetch_treasury_data",
        create_autospec(
            macro_mod.fetch_treasury_data,
            return_value={
                "source": "us_treasury_fiscaldata",
                "start": tga_rows[0]["observation_date"],
                "end": latest_date,
                "count": len(tga_rows),
                "rows": tga_rows,
            },
        ),
    )

    ohlcv_bars = [
        {
            "date": (start_d + timedelta(days=i)).isoformat(),
            "open": 100.0 + i,
            "high": 105.0 + i,
            "low": 99.0 + i,
            "close": 102.0 + i,
            "volume": 10_000_000 + i,
        }
        for i in range(240)
    ]
    monkeypatch.setattr(
        market_impl,
        "fetch_daily_prices",
        create_autospec(
            market_impl.fetch_daily_prices,
            return_value=("NVDA daily", {"symbol": "NVDA", "ohlcv": ohlcv_bars}),
        ),
    )

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, load_plugins=False)

    with _bind_principal(_make_principal(user_id="ext-series-cap")):
        # 1. Treasury TGA series: indented MCP text exceeds 24k -> retains newest rows in ascending order.
        raw_tga = await server.call_tool(
            "get_macro_data",
            {"action": "series", "series_id": "tga", "limit": 240},
        )
        assert isinstance(raw_tga, CallToolResult)
        assert raw_tga.is_error is False
        assert len(raw_tga.content[0].text) <= guards.MAX_RESPONSE_CHARS  # type: ignore[union-attr]
        tga_out = raw_tga.structured_content
        assert isinstance(tga_out, dict)
        assert tga_out["truncated"] is True
        assert 0 < len(tga_out["rows"]) < 240
        assert tga_out["count"] == len(tga_out["rows"])
        kept_tga_dates = [r["observation_date"] for r in tga_out["rows"]]
        assert kept_tga_dates[-1] == latest_date
        assert kept_tga_dates == sorted(kept_tga_dates)

        # 2. Daily bars (list-of-lists): retains newest bars in ascending order within MCP text cap.
        raw_bars = await server.call_tool(
            "get_market_data",
            {"action": "daily_bars", "symbols": ["NVDA"], "period": "1y", "limit": 240},
        )
        assert isinstance(raw_bars, CallToolResult)
        assert raw_bars.is_error is False
        assert len(raw_bars.content[0].text) <= guards.MAX_RESPONSE_CHARS  # type: ignore[union-attr]
        bars_out = raw_bars.structured_content
        assert isinstance(bars_out, dict)
        assert bars_out["truncated"] is True
        assert 0 < len(bars_out["rows"]) < 240
        assert bars_out["count"] == len(bars_out["rows"])
        kept_bar_dates = [r[0] for r in bars_out["rows"]]
        assert kept_bar_dates[-1] == latest_date
        assert kept_bar_dates == sorted(kept_bar_dates)


@pytest.mark.asyncio
async def test_deadline_computed_in_worker_thread_and_enforced_across_http_read_loop(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
    tmp_path: Path,
) -> None:
    """FRED remaining time is computed inside the worker thread and SEC/Macro HTTP read loops stop at absolute deadline."""
    import http.client
    import time as _time
    import urllib.request

    from plugins.dalton_macro import dalton_macro_mcp_server as macro_mod
    from plugins.dalton_sec import dalton_sec_mcp_server as sec_mod

    # 1. Worker-thread queue delay consumes deadline before fetch_fred_series starts -> timeout before dispatch.
    monkeypatch.setattr(data_tools, "_BLOCKING_IO_TIMEOUT_SECONDS", 0.08)
    orig_run_blocking = data_tools._run_blocking

    async def _delayed_run_blocking(fn: Any, /, *args: Any, **kwargs: Any) -> Any:
        import asyncio

        await asyncio.sleep(0.12)
        return await orig_run_blocking(fn, *args, **kwargs)

    monkeypatch.setattr(
        data_tools,
        "_run_blocking",
        create_autospec(orig_run_blocking, side_effect=_delayed_run_blocking),
    )
    fred_spy = create_autospec(macro_mod.fetch_fred_series)
    monkeypatch.setattr(macro_mod, "fetch_fred_series", fred_spy)

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, load_plugins=False)

    with _bind_principal(_make_principal(user_id="ext-worker-deadline")):
        is_err, res = await _call_tool(
            server, "get_macro_data", {"action": "series", "series_id": "DGS10"}
        )
    assert is_err is True
    assert res["error"] == "timeout"
    fred_spy.assert_not_called()

    # 2. Macro `_http_get_text` read loop stops when slow trickle chunks exceed one absolute deadline.
    macro_chunks_read = 0

    def _trickle_macro_read(amt: int | None = None) -> bytes:
        nonlocal macro_chunks_read
        del amt
        macro_chunks_read += 1
        _time.sleep(0.06)
        return b"2026-11-01,4.2\n"

    orig_urlopen = urllib.request.urlopen

    fake_macro_resp = create_autospec(http.client.HTTPResponse, instance=True)
    fake_macro_resp.__enter__.return_value = fake_macro_resp
    fake_macro_resp.__exit__.return_value = False
    fake_macro_resp.read1.side_effect = _trickle_macro_read

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        create_autospec(orig_urlopen, return_value=fake_macro_resp),
    )
    with pytest.raises(TimeoutError):
        macro_mod._http_get_text("https://fred.stlouisfed.org/graph/fredgraph.csv", timeout=0.1)
    assert 1 <= macro_chunks_read <= 3
    fake_macro_resp.read.assert_not_called()

    # 3. SEC `_http_get_json` read loop stops when slow trickle chunks exceed one absolute deadline.
    monkeypatch.setenv("DALTON_SEC_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(sec_mod, "_LAST_HTTP_TS", 0.0)
    sec_chunks_read = 0

    def _trickle_sec_read(amt: int | None = None) -> bytes:
        nonlocal sec_chunks_read
        del amt
        sec_chunks_read += 1
        _time.sleep(0.06)
        return b'{"part": 1}'

    fake_sec_resp = create_autospec(http.client.HTTPResponse, instance=True)
    fake_sec_resp.__enter__.return_value = fake_sec_resp
    fake_sec_resp.__exit__.return_value = False
    fake_sec_resp.read1.side_effect = _trickle_sec_read

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        create_autospec(orig_urlopen, return_value=fake_sec_resp),
    )
    with pytest.raises(TimeoutError):
        sec_mod._http_get_json(
            "https://data.sec.gov/submissions/CIK0001045810.json",
            "test_trickle_sec",
            timeout=0.1,
        )
    assert 1 <= sec_chunks_read <= 3
    fake_sec_resp.read.assert_not_called()


@pytest.mark.asyncio
async def test_yield_curve_marks_failed_maturities_truncated_and_times_out_when_empty(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """Partial yield_curve failures list failed_maturities + truncated=True; total failure returns timeout."""
    from plugins.dalton_macro import dalton_macro_mcp_server as macro_mod

    def _partial_fred(
        series: str,
        start: str,
        end: str,
        vintage: str | None = None,
        *,
        limit: int | None = None,
        fetch: Any = None,
        timeout: float | None = None,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        del start, end, vintage, limit, fetch, timeout, deadline
        if series in ("DGS10", "DGS30"):
            raise TimeoutError(f"{series} timed out")
        return {
            "rows": [{"observation_date": "2026-12-01", "value": "4.25"}],
        }

    orig_fetch_fred = macro_mod.fetch_fred_series

    monkeypatch.setattr(
        macro_mod,
        "fetch_fred_series",
        create_autospec(orig_fetch_fred, side_effect=_partial_fred),
    )

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, load_plugins=False)

    with _bind_principal(_make_principal(user_id="ext-yc-user")):
        err_p, res_p = await _call_tool(
            server, "get_macro_data", {"action": "yield_curve"}
        )
        assert err_p is False
        assert res_p["truncated"] is True
        assert res_p["failed_maturities"] == ["10Y", "30Y"]
        assert [m["maturity"] for m in res_p["maturities"]] == ["3M", "2Y", "5Y"]

    monkeypatch.setattr(
        macro_mod,
        "fetch_fred_series",
        create_autospec(
            orig_fetch_fred,
            side_effect=TimeoutError("all tenors timed out"),
        ),
    )
    with _bind_principal(_make_principal(user_id="ext-yc-user")):
        err_all, res_all = await _call_tool(
            server, "get_macro_data", {"action": "yield_curve"}
        )
        assert err_all is True
        assert res_all["error"] == "timeout"
        assert res_all["retryable"] is True


def test_core_readable_library_prefixes_separation_from_plugins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core prefix table only keeps built-in `wiki`; commercial prefixes come from enabled plugins."""
    assert data_tools._BUILTIN_READABLE_LIBRARY_PREFIXES == frozenset({"wiki"})

    # Core profile without extra plugins: only `wiki` is fetchable.
    monkeypatch.delenv("DALTON_EXTRA_PLUGINS_DIR", raising=False)
    monkeypatch.setenv("DALTON_PROFILE", "core")
    assert data_tools._readable_library_prefixes() == frozenset({"wiki"})
    assert data_tools._is_fetchable_library_doc_id("wiki:42") is True
    for non_core in ("mail:1", "digest:2", "tmtb:3", "funda:4"):
        assert data_tools._is_fetchable_library_doc_id(non_core) is False

    # Everflow profile with extra plugins dir: plugin supplies mail/digest/tmtb/funda gated by capabilities.
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))
    ef_prefixes = data_tools._readable_library_prefixes()
    assert {"wiki", "mail", "digest", "tmtb", "funda"}.issubset(ef_prefixes)

    # Disabling a specific capability removes only its declared prefix.
    monkeypatch.setenv("DALTON_CAP_TMTB", "0")
    gated_prefixes = data_tools._readable_library_prefixes()
    assert "tmtb" not in gated_prefixes
    assert {"wiki", "mail", "digest", "funda"}.issubset(gated_prefixes)


# ---------------------------------------------------------------------------
# 9. Round-4 review fixes: non-blocking read1 chunks with deadline,
#    yield_curve empty tenors, cnhk search/doc_id stability, XBRL facts tail
#    truncation, and independent per-capability plugin prefix gating
# ---------------------------------------------------------------------------


def test_r4_http_read_uses_read1_chunks_and_stops_at_deadline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Macro and SEC HTTP readers use read1(<=64KB) rather than blocking read(n) and stop at the shared deadline."""
    import http.client
    import io
    import time as _time
    import urllib.request

    from plugins.dalton_macro import dalton_macro_mcp_server as macro_mod
    from plugins.dalton_sec import dalton_sec_mcp_server as sec_mod

    class _SlowTrickleRaw(io.RawIOBase):
        def __init__(self) -> None:
            self.calls = 0

        def readable(self) -> bool:
            return True

        def readinto(self, b: bytearray | memoryview) -> int:
            self.calls += 1
            _time.sleep(0.05)
            payload = b"12345678"
            n = min(len(b), len(payload))
            b[:n] = payload[:n]
            return n

    # 1. Real BufferedReader: read(65536) would block for thousands of calls; read1 stops promptly at deadline.
    raw_macro = _SlowTrickleRaw()
    t0 = _time.monotonic()
    with pytest.raises(TimeoutError):
        macro_mod._read_response_with_deadline(
            io.BufferedReader(raw_macro),
            deadline=t0 + 0.09,
        )
    assert 1 <= raw_macro.calls <= 3
    assert (_time.monotonic() - t0) < 0.5

    raw_sec = _SlowTrickleRaw()
    t1 = _time.monotonic()
    with pytest.raises(TimeoutError):
        sec_mod._read_response_with_deadline(
            io.BufferedReader(raw_sec),
            deadline=t1 + 0.09,
        )
    assert 1 <= raw_sec.calls <= 3
    assert (_time.monotonic() - t1) < 0.5

    # 2. Autospec HTTPResponse verifies read1(<=64KB) is called and blocking read(n) is never called.
    orig_urlopen = urllib.request.urlopen
    macro_amts: list[int] = []

    def _macro_read1(n: int = -1) -> bytes:
        macro_amts.append(n)
        _time.sleep(0.05)
        return b"2026-11-01,4.2\n"

    fake_macro_resp = create_autospec(http.client.HTTPResponse, instance=True)
    fake_macro_resp.__enter__.return_value = fake_macro_resp
    fake_macro_resp.__exit__.return_value = False
    fake_macro_resp.read.side_effect = AssertionError("must not call blocking read(n)")
    fake_macro_resp.read1.side_effect = _macro_read1
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        create_autospec(orig_urlopen, return_value=fake_macro_resp),
    )
    with pytest.raises(TimeoutError):
        macro_mod._http_get_text("https://fred.stlouisfed.org/graph/fredgraph.csv", timeout=0.09)
    assert macro_amts and all(0 < a <= 65536 for a in macro_amts)
    fake_macro_resp.read.assert_not_called()

    monkeypatch.setenv("DALTON_SEC_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(sec_mod, "_LAST_HTTP_TS", 0.0)
    sec_amts: list[int] = []

    def _sec_read1(n: int = -1) -> bytes:
        sec_amts.append(n)
        _time.sleep(0.05)
        return b'{"part":1}'

    fake_sec_resp = create_autospec(http.client.HTTPResponse, instance=True)
    fake_sec_resp.__enter__.return_value = fake_sec_resp
    fake_sec_resp.__exit__.return_value = False
    fake_sec_resp.read.side_effect = AssertionError("must not call blocking read(n)")
    fake_sec_resp.read1.side_effect = _sec_read1
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        create_autospec(orig_urlopen, return_value=fake_sec_resp),
    )
    with pytest.raises(TimeoutError):
        sec_mod._http_get_json(
            "https://data.sec.gov/submissions/CIK0001045810.json",
            "test_r4_sec_read1",
            timeout=0.09,
        )
    assert sec_amts and all(0 < a <= 65536 for a in sec_amts)
    fake_sec_resp.read.assert_not_called()


@pytest.mark.asyncio
async def test_r4_yield_curve_empty_maturities_failed_and_all_empty_times_out(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """Empty yield_curve tenors count as failed_maturities (+truncated); zero valid quotes returns timeout."""
    from plugins.dalton_macro import dalton_macro_mcp_server as macro_mod

    orig_fetch_fred = macro_mod.fetch_fred_series

    def _partial_empty(
        series: str,
        start: str,
        end: str,
        vintage: str | None = None,
        *,
        limit: int | None = None,
        fetch: Any = None,
        timeout: float | None = None,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        del start, end, vintage, limit, fetch, timeout, deadline
        if series == "DGS10":
            return {"rows": []}
        if series == "DGS30":
            return {"rows": [{"observation_date": "2026-12-01", "value": None}]}
        return {"rows": [{"observation_date": "2026-12-01", "value": "4.20"}]}

    monkeypatch.setattr(
        macro_mod,
        "fetch_fred_series",
        create_autospec(orig_fetch_fred, side_effect=_partial_empty),
    )

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, load_plugins=False)

    with _bind_principal(_make_principal(user_id="ext-r4-yc")):
        err_p, res_p = await _call_tool(
            server, "get_macro_data", {"action": "yield_curve"}
        )
        assert err_p is False
        assert res_p["truncated"] is True
        assert res_p["failed_maturities"] == ["10Y", "30Y"]
        assert [m["maturity"] for m in res_p["maturities"]] == ["3M", "2Y", "5Y"]

    # When zero tenors have valid quotes (even without upstream exceptions), return timeout.
    monkeypatch.setattr(
        macro_mod,
        "fetch_fred_series",
        create_autospec(
            orig_fetch_fred,
            return_value={"rows": [{"observation_date": "2026-12-01", "value": None}]},
        ),
    )
    with _bind_principal(_make_principal(user_id="ext-r4-yc")):
        err_empty, res_empty = await _call_tool(
            server, "get_macro_data", {"action": "yield_curve"}
        )
        assert err_empty is True
        assert res_empty["error"] == "timeout"
        assert res_empty["retryable"] is True


@pytest.mark.asyncio
async def test_r4_cnhk_search_requires_symbol_never_calls_ask_and_only_numbers_filings(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """cnhk_filings(search) rejects missing/unidentifiable symbol_or_code without calling ask, and only numbers real filing records."""
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))

    mock_client = create_autospec(research_client.ResearchHostClient, instance=True)
    mock_client.call_tool.return_value = {
        "ok": True,
        "rows": [
            {
                "index": 1,
                "title": "腾讯控股 2026年中期报告",
                "date": "2026-08-14",
                "pdf_link": "https://www.hkexnews.hk/00700_interim.pdf",
            },
            {
                "index": 2,
                "metric": "non_filing_row_without_title_or_pdf",
            },
        ],
    }

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, research_client=mock_client, load_plugins=True)

    with _bind_principal(_make_principal(user_id="ext-r4-cnhk-search")):
        # Missing symbol_or_code (query only) -> prompt for symbol_or_code, never call cnhk/ask.
        err_q, res_q = await _call_tool(
            server, "cnhk_filings", {"action": "search", "query": "腾讯业绩"}
        )
        assert err_q is True
        assert res_q["error"] == "invalid_argument"
        assert "symbol_or_code" in res_q["message"]

        # Unidentifiable symbol_or_code -> prompt for symbol_or_code, never call cnhk/ask.
        err_bad, res_bad = await _call_tool(
            server,
            "cnhk_filings",
            {"action": "search", "symbol_or_code": "腾讯", "query": "业绩"},
        )
        assert err_bad is True
        assert res_bad["error"] == "invalid_argument"
        assert "symbol_or_code" in res_bad["message"]
        mock_client.call_tool.assert_not_awaited()

        # Valid symbol_or_code -> calls cnhk/filings only and only assigns doc_id to actual filing records.
        err_ok, res_ok = await _call_tool(
            server,
            "cnhk_filings",
            {"action": "search", "symbol_or_code": "700.HK", "market": "HK"},
        )
        assert err_ok is False
        assert res_ok["count"] == 1
        assert len(res_ok["filings"]) == 1
        assert res_ok["filings"][0]["doc_id"].startswith("cnhk:00700:2026-08-14:")

    assert mock_client.call_tool.await_count == 1
    assert mock_client.call_tool.call_args.args[:2] == ("cnhk", "filings")


@pytest.mark.asyncio
async def test_r4_cnhk_doc_id_stable_across_index_changes_and_rejects_index_lookup(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """cnhk doc_id is derived from stable fields (pdf_link or date+title), survives upstream index renumbering, and rejects index-only read."""
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))

    filing_with_pdf = {
        "title": "腾讯控股 2026年第三季度业绩公告",
        "date": "2026-11-12",
        "pdf_link": "https://www.hkexnews.hk/00700_2026q3.pdf",
    }
    filing_title_only = {
        "title": "翌日披露报表",
        "date": "2026-11-12",
    }

    search_payload = {
        "ok": True,
        "rows": [
            {"index": 1, **filing_with_pdf},
            {"index": 2, **filing_title_only},
        ],
    }
    # Reversed order on subsequent read: upstream re-numbers index starting at 1.
    read_payload_reversed = {
        "ok": True,
        "rows": [
            {"index": 1, **filing_title_only},
            {"index": 2, **filing_with_pdf},
        ],
    }

    mock_client = create_autospec(research_client.ResearchHostClient, instance=True)
    mock_client.call_tool.side_effect = [
        search_payload,
        read_payload_reversed,
        read_payload_reversed,
    ]

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, research_client=mock_client, load_plugins=True)

    with _bind_principal(_make_principal(user_id="ext-r4-cnhk-stable")):
        err_s, res_s = await _call_tool(
            server,
            "cnhk_filings",
            {"action": "search", "symbol_or_code": "700.HK", "market": "HK"},
        )
        assert err_s is False
        doc_id_pdf = res_s["filings"][0]["doc_id"]
        doc_id_title = res_s["filings"][1]["doc_id"]
        assert doc_id_pdf != doc_id_title

        # Both reads match the exact original filing despite flipped upstream `index`.
        err_r1, res_r1 = await _call_tool(
            server, "cnhk_filings", {"action": "read", "doc_id": doc_id_pdf}
        )
        assert err_r1 is False
        assert res_r1["title"] == filing_with_pdf["title"]
        assert res_r1["pdf_link"] == filing_with_pdf["pdf_link"]

        err_r2, res_r2 = await _call_tool(
            server, "cnhk_filings", {"action": "read", "doc_id": doc_id_title}
        )
        assert err_r2 is False
        assert res_r2["title"] == filing_title_only["title"]

        # Index-only IDs (even with symbol_or_code) must be rejected and never matched by `index`.
        for idx_id in ("cnhk:1", "1"):
            err_idx, res_idx = await _call_tool(
                server,
                "cnhk_filings",
                {"action": "read", "doc_id": idx_id, "symbol_or_code": "700.HK"},
            )
            assert err_idx is True
            assert res_idx["error"] == "invalid_argument"

    assert mock_client.call_tool.await_count == 3


@pytest.mark.asyncio
async def test_cnhk_doc_id_uses_announcement_id_and_keeps_old_ids_readable(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """Same-day same-title filings without a PDF get distinct ids; PDF ids and saved old ids still resolve."""
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))

    with_pdf = {
        "title": "腾讯控股 2026年第三季度业绩公告",
        "date": "2026-11-12",
        "pdf_link": "https://www.hkexnews.hk/00700_2026q3.pdf",
        "announcement_id": "1200000001",
    }
    twin_a = {"title": "董事会会议通告", "date": "2026-11-12", "pdf_link": "", "announcement_id": "1200000002", "content": "正文甲"}
    twin_b = {"title": "董事会会议通告", "date": "2026-11-12", "pdf_link": "", "announcement_id": "1200000003", "content": "正文乙"}
    no_upstream_id = {"title": "翌日披露报表", "date": "2026-11-12", "pdf_link": ""}
    unique_no_pdf = {
        "title": "股份发行人的证券变动月报表",
        "date": "2026-11-12",
        "pdf_link": "",
        "announcement_id": "1200000004",
        "content": "正文丙",
    }
    payload = {"ok": True, "rows": [with_pdf, twin_a, twin_b, no_upstream_id, unique_no_pdf]}

    mock_client = create_autospec(research_client.ResearchHostClient, instance=True)
    mock_client.call_tool.return_value = payload

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, research_client=mock_client, load_plugins=True)

    old_title_digest = hashlib.sha256("2026-11-12|翌日披露报表".encode()).hexdigest()[:12]

    with _bind_principal(_make_principal(user_id="ext-cnhk-annid")):
        err_s, res_s = await _call_tool(
            server,
            "cnhk_filings",
            {"action": "search", "symbol_or_code": "700.HK", "market": "HK"},
        )
        assert err_s is False
        ids = [f["doc_id"] for f in res_s["filings"]]
        # PDF-linked filing keeps the id the old formula produced.
        assert ids[0] == "cnhk:00700:2026-11-12:0d3faad05215"
        # Twins get distinct ids and each reads back as itself.
        assert ids[1] != ids[2]
        for doc_id, twin in ((ids[1], twin_a), (ids[2], twin_b)):
            err_r, res_r = await _call_tool(
                server, "cnhk_filings", {"action": "read", "doc_id": doc_id}
            )
            assert err_r is False
            assert res_r["content_slice"] == twin["content"]
        # Without an upstream id the date|title fallback is unchanged.
        assert ids[3] == f"cnhk:00700:2026-11-12:{old_title_digest}"

        # An id saved before announcement_id existed (date|title hash) still resolves
        # when exactly one announcement carries it.
        legacy_unique_id = (
            "cnhk:00700:2026-11-12:"
            + hashlib.sha256("2026-11-12|股份发行人的证券变动月报表".encode()).hexdigest()[:12]
        )
        assert legacy_unique_id not in ids
        err_l, res_l = await _call_tool(
            server, "cnhk_filings", {"action": "read", "doc_id": legacy_unique_id}
        )
        assert err_l is False
        assert res_l["content_slice"] == unique_no_pdf["content"]

        # The twins share one old id: never pick one by upstream order, ask to search again.
        legacy_twin_id = (
            "cnhk:00700:2026-11-12:"
            + hashlib.sha256("2026-11-12|董事会会议通告".encode()).hexdigest()[:12]
        )
        err_a, res_a = await _call_tool(
            server, "cnhk_filings", {"action": "read", "doc_id": legacy_twin_id}
        )
        assert err_a is True
        assert res_a["error"] == "conflict"
        assert "search" in res_a["message"]


@pytest.mark.asyncio
async def test_r4_xbrl_facts_truncation_retains_latest_quarters_in_ascending_order(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """When XBRL concepts payload exceeds the MCP JSON cap, nested facts keep the latest quarters in ascending order."""
    from plugins.dalton_sec import dalton_sec_mcp_server as sec_mod

    quarters = [
        ("2023Q4", "2023-12-31"),
        ("2024Q1", "2024-03-31"),
        ("2024Q2", "2024-06-30"),
        ("2024Q3", "2024-09-30"),
        ("2024Q4", "2024-12-31"),
        ("2025Q1", "2025-03-31"),
        ("2025Q2", "2025-06-30"),
        ("2025Q3", "2025-09-30"),
        ("2025Q4", "2025-12-31"),
        ("2026Q1", "2026-03-31"),
        ("2026Q2", "2026-06-30"),
        ("2026Q3", "2026-09-30"),
    ]

    def _make_concept(name: str) -> dict[str, Any]:
        facts = [
            {
                "calendar_period": cp,
                "fiscal_period": f"FY{cp}",
                "end": end_d,
                "filed": end_d,
                "val": 10_000_000_000 + idx * 1_000_000_000,
                "unit": "USD",
                "form": "10-Q",
                "accession_no": f"0001045810-26-{idx:06d}",
                "note": f"{name} quarterly detail " + ("X" * 350),
            }
            for idx, (cp, end_d) in enumerate(quarters)
        ]
        return {
            "status": "ok",
            "requested_concept": name,
            "resolved_concept": f"us-gaap:{name}",
            "label": name,
            "end": quarters[-1][1],
            "facts": facts,
        }

    normalized_payload = {
        "concepts": {
            "revenue": _make_concept("revenue"),
            "net_income": _make_concept("net_income"),
            "eps_diluted": _make_concept("eps_diluted"),
        }
    }

    monkeypatch.setattr(
        sec_mod,
        "resolve_cik",
        create_autospec(sec_mod.resolve_cik, return_value=("0001045810", "NVIDIA CORP")),
    )
    monkeypatch.setattr(
        sec_mod,
        "fetch_company_facts",
        create_autospec(sec_mod.fetch_company_facts, return_value={"facts": {}}),
    )
    monkeypatch.setattr(
        sec_mod,
        "fetch_submissions",
        create_autospec(sec_mod.fetch_submissions, return_value={}),
    )
    monkeypatch.setattr(
        sec_mod,
        "normalize_company_facts",
        create_autospec(sec_mod.normalize_company_facts, return_value=normalized_payload),
    )

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, load_plugins=False)

    with _bind_principal(_make_principal(user_id="ext-r4-xbrl")):
        raw = await server.call_tool(
            "sec_filings",
            {"action": "xbrl_facts", "symbol": "NVDA", "concept": "revenue,net_income,eps_diluted"},
        )
        assert isinstance(raw, CallToolResult)
        assert raw.is_error is False
        assert len(raw.content[0].text) <= guards.MAX_RESPONSE_CHARS  # type: ignore[union-attr]
        out = raw.structured_content
        assert isinstance(out, dict)
        assert out["truncated"] is True
        concepts_out = out["concepts"]
        assert set(concepts_out.keys()) == {"revenue", "net_income", "eps_diluted"}
        expected_tail = ["2025-12-31", "2026-03-31", "2026-06-30", "2026-09-30"]
        for cname in ("revenue", "net_income", "eps_diluted"):
            kept_ends = [f["end"] for f in concepts_out[cname]["facts"]]
            assert kept_ends == expected_tail
            assert kept_ends == sorted(kept_ends)


@pytest.mark.asyncio
async def test_r4_plugin_readable_prefixes_follow_own_capabilities_not_connector_tools(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """mail/digest/tmtb/funda prefixes follow sales_notes/tmtb/funda_ai capabilities independently of alphaengine/estimates/cn_hk."""
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))

    # Disable all three unrelated connector tool capabilities.
    monkeypatch.setenv("DALTON_CAP_ALPHAENGINE", "0")
    monkeypatch.setenv("DALTON_CAP_ESTIMATES", "0")
    monkeypatch.setenv("DALTON_CAP_CN_HK", "0")

    prefixes = data_tools._readable_library_prefixes()
    assert {"wiki", "mail", "digest", "tmtb", "funda"}.issubset(prefixes)

    # Search includes mail/digest/tmtb/funda hits while connector tools remain unregistered.
    mock_client = create_autospec(research_client.ResearchHostClient, instance=True)
    mock_client.call_tool.return_value = {
        "ok": True,
        "status": "ok",
        "results": [
            {"document_id": "mail:101", "title": "Sales Mail Note", "date": "2026-12-01"},
            {"document_id": "digest:102", "title": "Daily Digest", "date": "2026-12-01"},
            {"document_id": "tmtb:103", "title": "TMTB Summary", "date": "2026-12-01"},
            {"document_id": "funda:104", "title": "Funda AI Memo", "date": "2026-12-01"},
        ],
    }
    monkeypatch.setattr(
        agent_tools.ws_db,
        "get_workspaces_for_user",
        create_autospec(agent_tools.ws_db.get_workspaces_for_user, return_value=([], 0)),
    )
    monkeypatch.setattr(
        agent_tools.verdict_db,
        "list_user_verdicts",
        create_autospec(agent_tools.verdict_db.list_user_verdicts, return_value=[]),
    )
    monkeypatch.setattr(
        agent_tools.monitor_service,
        "list_monitors_for_user",
        create_autospec(agent_tools.monitor_service.list_monitors_for_user, return_value=[]),
    )
    monkeypatch.setattr(
        agent_tools.shared_documents,
        "list_shared_documents_for_user",
        create_autospec(
            agent_tools.shared_documents.list_shared_documents_for_user,
            return_value=[],
        ),
    )

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, research_client=mock_client, load_plugins=True)
    registered_names = {t.name for t in await server.list_tools()}
    assert EVERFLOW_PLUGIN_TOOLS.isdisjoint(registered_names)

    with _bind_principal(_make_principal(user_id="ext-r4-prefixes")):
        err_s, res_s = await _call_tool(server, "search", {"query": "NVDA"})
        assert err_s is False
        ids = {r["id"] for r in res_s["results"]}
        assert {"lib:mail:101", "lib:digest:102", "lib:tmtb:103", "lib:funda:104"} == ids

    # Now disable sales_notes and funda_ai individually: only tmtb (plus built-in wiki) stays enabled.
    monkeypatch.setenv("DALTON_CAP_SALES_NOTES", "0")
    monkeypatch.setenv("DALTON_CAP_FUNDA_AI", "0")
    narrowed = data_tools._readable_library_prefixes()
    assert "tmtb" in narrowed
    assert "wiki" in narrowed
    assert {"mail", "digest", "funda"}.isdisjoint(narrowed)

    with _bind_principal(_make_principal(user_id="ext-r4-prefixes")):
        err_s2, res_s2 = await _call_tool(server, "search", {"query": "NVDA"})
        assert err_s2 is False
        assert [r["id"] for r in res_s2["results"]] == ["lib:tmtb:103"]


# ---------------------------------------------------------------------------
# 10. Round-5 review fixes: CN/HK UTC+8 filing dates across timezones,
#     SEC Content-Length completeness before parse/cache, and CN/HK partial /
#     page_error lookup returning retryable upstream_error instead of not_found
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r5_cnhk_search_read_cross_timezone_uses_utc8_dates(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """Under US Eastern TZ, Beijing-morning filings get UTC+8 doc_ids and round-trip search -> read cleanly."""
    from datetime import timedelta
    import importlib.util
    import os
    import sys
    import time as _time
    import types

    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))

    # Load real fetch_announcements.py (stubbing absent optional OCR libs via create_autospec).
    for mod_name in ("fitz", "pytesseract"):
        if mod_name not in sys.modules and importlib.util.find_spec(mod_name) is None:
            monkeypatch.setitem(
                sys.modules,
                mod_name,
                create_autospec(types.ModuleType, instance=True),
            )
    fa_path = (
        REPO_ROOT
        / "scripts"
        / "dalton"
        / "research_runtime"
        / "skills"
        / "cn-hk-findata"
        / "fetch_announcements.py"
    )
    fa_spec = importlib.util.spec_from_file_location("test_r5_fetch_announcements", fa_path)
    assert fa_spec is not None and fa_spec.loader is not None
    fa_mod = importlib.util.module_from_spec(fa_spec)
    fa_spec.loader.exec_module(fa_mod)

    # Published at 08:30 CST (UTC+8) on Beijing today == 19:30 EST / 20:30 EDT previous day in US Eastern.
    cn_tz = timezone(timedelta(hours=8))
    today_cn = datetime.now(cn_tz).date()
    beijing_iso = today_cn.isoformat()
    eastern_prev_iso = (today_cn - timedelta(days=1)).isoformat()
    beijing_morning = datetime(
        today_cn.year, today_cn.month, today_cn.day, 8, 30, 0, tzinfo=cn_tz
    )
    ts_ms = int(beijing_morning.timestamp() * 1000)
    real_resp_cls = fa_mod.requests.Response
    seen_sedates: list[str] = []

    def _fake_cninfo_post(
        url: str,
        data: dict[str, Any] | None = None,
        headers: Any = None,
        timeout: float = 20,
    ) -> Any:
        del headers, timeout
        resp = create_autospec(real_resp_cls, instance=True)
        resp.raise_for_status.return_value = None
        if "topSearch" in url:
            resp.json.return_value = [{"orgId": "9900000700"}]
            return resp
        se_date = str((data or {}).get("seDate") or "")
        seen_sedates.append(se_date)
        d_from, _, d_to = se_date.partition("~")
        # cninfo filters seDate strictly by Beijing (UTC+8) date: beijing_iso.
        if d_from <= beijing_iso <= d_to:
            anns = [
                {
                    "announcementTitle": "腾讯控股 2026年第三季度业绩公告",
                    "announcementTime": ts_ms,
                    "adjunctUrl": f"finalpage/{beijing_iso}/00700_q3.PDF",
                }
            ]
        else:
            anns = []
        resp.json.return_value = {
            "announcements": anns,
            "hasMore": False,
            "totalAnnouncement": len(anns),
        }
        return resp

    monkeypatch.setattr(
        fa_mod.requests,
        "post",
        create_autospec(fa_mod.requests.post, side_effect=_fake_cninfo_post),
    )

    # Run both search and read while process local TZ is US Eastern (America/New_York).
    prev_tz = os.environ.get("TZ")
    has_tzset = hasattr(_time, "tzset")
    os.environ["TZ"] = "America/New_York"
    if has_tzset:
        _time.tzset()
    try:
        # Sanity check: naive local fromtimestamp would wrongly format as previous day in US Eastern.
        if has_tzset:
            assert datetime.fromtimestamp(ts_ms / 1000.0).strftime("%Y-%m-%d") == eastern_prev_iso

        rh_calls: list[dict[str, Any]] = []

        async def _fake_rh_call(
            connector_id: str,
            tool_name: str,
            arguments: dict[str, Any],
            *,
            user_id: str,
            timeout_s: float | None = None,
        ) -> dict[str, Any]:
            del user_id, timeout_s
            assert connector_id == "cnhk" and tool_name == "filings"
            rh_calls.append(dict(arguments))
            script_out = fa_mod.fetch_announcements(
                ticker=str(arguments["ticker"]),
                limit=int(arguments.get("limit") or 20),
                date_from=str(arguments["start"]),
                date_to=str(arguments["end"]),
            )
            return {
                "ok": True,
                "status": "ok",
                "data": script_out,
                "rows": script_out["rows"],
            }

        mock_client = create_autospec(research_client.ResearchHostClient, instance=True)
        mock_client.call_tool.side_effect = _fake_rh_call

        server = MCPServer(name="test-dalton")
        data_tools.register_data_tools(server, research_client=mock_client, load_plugins=True)

        with _bind_principal(_make_principal(user_id="ext-r5-cnhk-tz")):
            err_s, res_s = await _call_tool(
                server,
                "cnhk_filings",
                {"action": "search", "symbol_or_code": "700.HK", "market": "HK", "days": 90},
            )
            assert err_s is False
            assert res_s["count"] == 1
            filing = res_s["filings"][0]
            assert filing["date"] == beijing_iso
            assert filing["doc_id"].startswith(f"cnhk:00700:{beijing_iso}:")

            err_r, res_r = await _call_tool(
                server,
                "cnhk_filings",
                {"action": "read", "doc_id": filing["doc_id"]},
            )
            assert err_r is False
            assert res_r["action"] == "read"
            assert res_r["doc_id"] == filing["doc_id"]
            assert res_r["date"] == beijing_iso
            assert res_r["title"] == "腾讯控股 2026年第三季度业绩公告"

        # Search end date and single-day read lookup both used Beijing UTC+8 date.
        assert rh_calls[0]["end"] == beijing_iso
        assert rh_calls[1]["start"] == beijing_iso
        assert rh_calls[1]["end"] == beijing_iso
        assert seen_sedates[-1] == f"{beijing_iso}~{beijing_iso}"
    finally:
        if prev_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = prev_tz
        if has_tzset:
            _time.tzset()


@pytest.mark.asyncio
async def test_r5_sec_http_get_json_rejects_truncated_content_length_without_parsing_or_caching(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
    tmp_path: Path,
) -> None:
    """Truncated SEC body (bytes < Content-Length) raises IncompleteRead without JSON parsing or cache write, and maps to upstream_error."""
    import http.client
    import urllib.request

    from plugins.dalton_sec import dalton_sec_mcp_server as sec_mod

    monkeypatch.setenv("DALTON_SEC_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(sec_mod, "_LAST_HTTP_TS", 0.0)

    # 1. Premature EOF with syntactically valid JSON shorter than declared Content-Length (12 < 64).
    orig_urlopen = urllib.request.urlopen
    trunc_resp = create_autospec(http.client.HTTPResponse, instance=True)
    trunc_resp.__enter__.return_value = trunc_resp
    trunc_resp.__exit__.return_value = False
    trunc_resp.chunked = False
    trunc_resp.headers = {"Content-Length": "64"}
    trunc_resp.getheader.side_effect = lambda k, d=None: trunc_resp.headers.get(k, d)
    trunc_resp.read1.side_effect = [b'{"ok": true}', b""]
    trunc_resp.read.side_effect = AssertionError("must use read1")

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        create_autospec(orig_urlopen, return_value=trunc_resp),
    )
    loads_spy = create_autospec(json.loads, side_effect=json.loads)
    monkeypatch.setattr(sec_mod.json, "loads", loads_spy)

    with pytest.raises(http.client.IncompleteRead) as exc_info:
        sec_mod._http_get_json(
            "https://data.sec.gov/api/xbrl/companyfacts/CIK0001045810.json",
            "test_r5_sec_truncated",
            timeout=5.0,
        )
    assert exc_info.value.partial == b'{"ok": true}'
    assert exc_info.value.expected == 52
    loads_spy.assert_not_called()
    assert not (tmp_path / "test_r5_sec_truncated.json").exists()
    assert not (tmp_path / "test_r5_sec_truncated.tmp").exists()

    # 2. End-to-end via MCP gateway sec_filings(xbrl_facts): surfaces retryable upstream_error (not not_found/internal_error).
    monkeypatch.setattr(
        sec_mod,
        "resolve_cik",
        create_autospec(sec_mod.resolve_cik, return_value=("0001045810", "NVIDIA CORP")),
    )
    monkeypatch.setattr(sec_mod, "_LAST_HTTP_TS", 0.0)
    trunc_resp_2 = create_autospec(http.client.HTTPResponse, instance=True)
    trunc_resp_2.__enter__.return_value = trunc_resp_2
    trunc_resp_2.__exit__.return_value = False
    trunc_resp_2.chunked = False
    trunc_resp_2.headers = {"Content-Length": "100"}
    trunc_resp_2.getheader.side_effect = lambda k, d=None: trunc_resp_2.headers.get(k, d)
    trunc_resp_2.read1.side_effect = [b'{"facts": {}}', b""]
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        create_autospec(orig_urlopen, return_value=trunc_resp_2),
    )

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, load_plugins=False)
    with _bind_principal(_make_principal(user_id="ext-r5-sec-trunc")):
        err_sec, res_sec = await _call_tool(
            server, "sec_filings", {"action": "xbrl_facts", "symbol": "NVDA"}
        )
    assert err_sec is True
    assert res_sec["error"] == "upstream_error"
    assert res_sec["retryable"] is True
    assert not (tmp_path / "companyfacts_0001045810.json").exists()

    # 3. Complete body matching Content-Length parses and caches normally.
    monkeypatch.setattr(sec_mod, "_LAST_HTTP_TS", 0.0)
    ok_resp = create_autospec(http.client.HTTPResponse, instance=True)
    ok_resp.__enter__.return_value = ok_resp
    ok_resp.__exit__.return_value = False
    ok_resp.chunked = False
    ok_resp.headers = {"Content-Length": "12"}
    ok_resp.getheader.side_effect = lambda k, d=None: ok_resp.headers.get(k, d)
    ok_resp.read1.side_effect = [b'{"ok": ', b"true}", b""]
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        create_autospec(orig_urlopen, return_value=ok_resp),
    )
    parsed = sec_mod._http_get_json(
        "https://data.sec.gov/api/xbrl/companyfacts/CIK0001045810.json",
        "test_r5_sec_complete",
        timeout=5.0,
    )
    assert parsed == {"ok": True}
    assert (tmp_path / "test_r5_sec_complete.json").is_file()


@pytest.mark.asyncio
async def test_r5_cnhk_read_partial_or_page_error_returns_retryable_upstream_error(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """cnhk_filings(read) returns retryable upstream_error when unmatched under status='partial' or page_error, and not_found only when complete."""
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))

    target_row = {
        "index": 1,
        "title": "腾讯控股 2026年第三季度业绩公告",
        "date": "2026-11-12",
        "pdf_link": "https://static.cninfo.com.cn/finalpage/2026-11-12/00700_q3.PDF",
    }
    other_row = {
        "index": 1,
        "title": "翌日披露报表",
        "date": "2026-11-12",
        "pdf_link": "https://static.cninfo.com.cn/finalpage/2026-11-12/00700_other.PDF",
    }

    mock_client = create_autospec(research_client.ResearchHostClient, instance=True)
    mock_client.call_tool.side_effect = [
        # 1. search returns target_row -> yields stable doc_id
        {"ok": True, "status": "ok", "rows": [target_row]},
        # 2. read gets status="partial" without target_row -> retryable upstream_error
        {"ok": True, "status": "partial", "pagination_complete": False, "rows": [other_row]},
        # 3. read gets top-level page_error without target_row -> retryable upstream_error
        {"ok": True, "status": "ok", "page_error": "ReadTimeout: page 2 timed out", "rows": [other_row]},
        # 4. read gets nested data.page_error without target_row -> retryable upstream_error
        {
            "ok": True,
            "status": "ok",
            "data": {"ok": True, "page_error": "ConnectionError: reset", "rows": [other_row]},
        },
        # 5. read gets status="partial" WITH target_row present -> succeeds cleanly
        {"ok": True, "status": "partial", "pagination_complete": False, "rows": [other_row, target_row]},
        # 6. read gets complete query (status="ok", no page_error) without target_row -> not_found
        {"ok": True, "status": "ok", "pagination_complete": True, "rows": [other_row]},
    ]

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, research_client=mock_client, load_plugins=True)

    with _bind_principal(_make_principal(user_id="ext-r5-cnhk-partial")):
        err_s, res_s = await _call_tool(
            server,
            "cnhk_filings",
            {"action": "search", "symbol_or_code": "700.HK", "market": "HK"},
        )
        assert err_s is False
        doc_id = res_s["filings"][0]["doc_id"]

        # status="partial" + unmatched -> retryable upstream_error
        e1, r1 = await _call_tool(server, "cnhk_filings", {"action": "read", "doc_id": doc_id})
        assert e1 is True
        assert r1["error"] == "upstream_error"
        assert r1["retryable"] is True

        # top-level page_error + unmatched -> retryable upstream_error
        e2, r2 = await _call_tool(server, "cnhk_filings", {"action": "read", "doc_id": doc_id})
        assert e2 is True
        assert r2["error"] == "upstream_error"
        assert r2["retryable"] is True

        # nested data.page_error + unmatched -> retryable upstream_error
        e3, r3 = await _call_tool(server, "cnhk_filings", {"action": "read", "doc_id": doc_id})
        assert e3 is True
        assert r3["error"] == "upstream_error"
        assert r3["retryable"] is True

        # status="partial" + matched -> succeeds
        e4, r4 = await _call_tool(server, "cnhk_filings", {"action": "read", "doc_id": doc_id})
        assert e4 is False
        assert r4["title"] == target_row["title"]
        assert r4["pdf_link"] == target_row["pdf_link"]

        # complete query + unmatched -> not_found (non-retryable)
        e5, r5 = await _call_tool(server, "cnhk_filings", {"action": "read", "doc_id": doc_id})
        assert e5 is True
        assert r5["error"] == "not_found"
        assert r5["retryable"] is False


@pytest.mark.asyncio
async def test_item7_data_tools_chunked_deadline_timer_budget_and_cnhk_search_doc_id(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
    tmp_path: Any,
) -> None:
    """Lane 266 item 7: chunked read1 deadline, non-resetting timers, empty unmatched search, unique doc_id."""
    import http.client
    import io
    import time as _time

    from plugins.dalton_macro import dalton_macro_mcp_server as macro_mod
    from plugins.dalton_sec import dalton_sec_mcp_server as sec_mod

    # 7a) Chunked read1 decoding obeys deadline AND accurately decodes multi-chunk payloads.
    def _make_chunked_response(chunks: list[bytes], *, delay_s: float = 0.0) -> Any:
        it = iter(chunks)
        fp = create_autospec(io.BufferedReader, instance=True)

        def _read1(size: int = -1) -> bytes:
            if delay_s > 0:
                _time.sleep(delay_s)
            return next(it, b"")

        fp.read1.side_effect = _read1
        resp = create_autospec(http.client.HTTPResponse, instance=True)
        resp.chunked = True
        resp.chunk_left = None
        resp.fp = fp
        return resp

    # Valid multi-chunk decode for both SEC and macro helpers.
    payload_chunks = [b"5;ext=1\r\nhello", b"\r\n6\r\n world\r\n0\r\nX-Tr: 1\r\n\r\n"]
    assert (
        sec_mod._read_response_with_deadline(
            _make_chunked_response(payload_chunks),
            deadline=_time.monotonic() + 2.0,
        )
        == b"hello world"
    )
    assert (
        macro_mod._read_response_with_deadline(
            _make_chunked_response(payload_chunks),
            deadline=_time.monotonic() + 2.0,
        )
        == b"hello world"
    )

    # Slow chunk drip across read1() hits TimeoutError within deadline in both SEC and macro.
    drip_chunks = [b"1\r\na\r\n"] * 20 + [b"0\r\n\r\n"]
    with pytest.raises(TimeoutError):
        sec_mod._read_response_with_deadline(
            _make_chunked_response(drip_chunks, delay_s=0.04),
            deadline=_time.monotonic() + 0.08,
        )
    with pytest.raises(TimeoutError):
        macro_mod._read_response_with_deadline(
            _make_chunked_response(drip_chunks, delay_s=0.04),
            deadline=_time.monotonic() + 0.08,
        )

    # 7b-1) SEC _http_get_json computes deadline BEFORE cache check (slow cache check consumes budget).
    seen_sec_timeout: list[float] = []

    def _slow_cache_dir() -> Any:
        _time.sleep(0.15)
        return tmp_path

    fast_resp = create_autospec(http.client.HTTPResponse, instance=True)
    fast_resp.chunked = False
    fast_resp.chunk_left = None
    fast_resp.fp = None
    fast_resp.__enter__.return_value = fast_resp
    fast_resp.__exit__.return_value = None
    fast_resp.read1.side_effect = [b'{"ok":true}', b""]
    fast_resp.read.side_effect = [b'{"ok":true}', b""]

    def _fake_urlopen(req: Any, *, timeout: float = 0.0) -> Any:
        seen_sec_timeout.append(timeout)
        return fast_resp

    monkeypatch.setattr(sec_mod, "_LAST_HTTP_TS", 0.0)
    monkeypatch.setattr(
        sec_mod,
        "_cache_dir",
        create_autospec(sec_mod._cache_dir, side_effect=_slow_cache_dir),
    )
    monkeypatch.setattr(
        sec_mod.urllib.request,
        "urlopen",
        create_autospec(sec_mod.urllib.request.urlopen, side_effect=_fake_urlopen),
    )

    res_sec = sec_mod._http_get_json(
        "https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json",
        cache_key="slow_cache_budget_test",
        timeout=1.0,
    )
    assert res_sec == {"ok": True}
    assert len(seen_sec_timeout) == 1
    assert 0 < seen_sec_timeout[0] <= 0.88  # Cache check consumed >= 0.15s of the 1.0s total budget.

    # 7b-2) Macro pagination shares one non-resetting deadline across pages even when deadline=None.
    seen_deadlines: list[float | None] = []
    seen_timeouts: list[float] = []

    def _two_page_http(
        url: str, *, timeout: float = 25.0, deadline: float | None = None
    ) -> str:
        seen_deadlines.append(deadline)
        seen_timeouts.append(timeout)
        page_num = len(seen_deadlines)
        if page_num == 1:
            _time.sleep(0.06)
        return json.dumps(
            {
                "data": [
                    {
                        "record_date": f"2026-11-0{page_num}",
                        "account_type": "Treasury General Account (TGA) Closing Balance",
                        "open_today_bal": "800000",
                    }
                ],
                "meta": {"total-pages": 2},
            }
        )

    patched_http = create_autospec(macro_mod._http_get_text, side_effect=_two_page_http)
    monkeypatch.setattr(macro_mod, "_http_get_text", patched_http)
    tr_res = macro_mod.fetch_treasury_data(
        "tga", "2026-11-01", "2026-11-30", fetch=macro_mod._http_get_text
    )
    assert tr_res["count"] == 2
    assert len(seen_deadlines) == 2
    assert seen_deadlines[0] is not None and seen_deadlines[0] == seen_deadlines[1]
    assert seen_timeouts[1] < seen_timeouts[0]

    # 7c) cnhk_filings search returns [] when query has zero hits (not the unfiltered list).
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))
    row_a = {
        "index": 1,
        "title": "腾讯控股 2026年第三季度业绩公告",
        "date": "2026-11-12",
        "pdf_link": "https://static.cninfo.com.cn/finalpage/2026-11-12/00700_q3.PDF",
    }
    row_b = {
        "index": 2,
        "title": "腾讯控股 股份回购补充公告",
        "date": "2026-11-12",
        "pdf_link": "https://static.cninfo.com.cn/finalpage/2026-11-12/00700_buyback.PDF",
    }
    mock_client = create_autospec(research_client.ResearchHostClient, instance=True)
    mock_client.call_tool.side_effect = [
        {"ok": True, "status": "ok", "rows": [row_a, row_b]},  # unmatched search
    ]

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, research_client=mock_client, load_plugins=True)

    with _bind_principal(_make_principal(user_id="ext-lane266-cnhk")):
        err_miss, res_miss = await _call_tool(
            server,
            "cnhk_filings",
            {
                "action": "search",
                "symbol_or_code": "700.HK",
                "market": "HK",
                "query": "绝对不存在的关键词XYZ",
            },
        )
        assert err_miss is False
        assert res_miss["filings"] == []
        assert res_miss["count"] == 0


@pytest.mark.asyncio
async def test_cnhk_search_filters_before_truncation_and_forwards_pagination_flags(
    monkeypatch: pytest.MonkeyPatch,
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """cnhk_filings(search) filters by query before [:20] cap and preserves upstream has_more/pagination_complete."""
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))

    filler_rows = [
        {
            "index": i + 1,
            "title": f"翌日披露报表 {i + 1}",
            "date": "2026-11-12",
            "pdf_link": f"https://static.cninfo.com.cn/finalpage/2026-11-12/filler_{i + 1}.PDF",
        }
        for i in range(21)
    ]
    target_row = {
        "index": 22,
        "title": "腾讯控股 2026年第三季度业绩公告",
        "date": "2026-11-12",
        "pdf_link": "https://static.cninfo.com.cn/finalpage/2026-11-12/00700_q3_hit.PDF",
    }

    mock_client = create_autospec(research_client.ResearchHostClient, instance=True)
    mock_client.call_tool.side_effect = [
        # 1) Match sits past the first 20 rows -> filtering before [:20] finds it!
        {
            "ok": True,
            "status": "ok",
            "rows": [*filler_rows, target_row],
            "has_more": True,
            "pagination_complete": False,
        },
        # 2) Zero hits with nested pagination flags -> flags forwarded verbatim!
        {
            "ok": True,
            "status": "ok",
            "data": {
                "rows": filler_rows[:2],
                "has_more": True,
                "pagination_complete": False,
            },
        },
    ]

    server = MCPServer(name="test-dalton")
    data_tools.register_data_tools(server, research_client=mock_client, load_plugins=True)

    with _bind_principal(_make_principal(user_id="ext-lane266-cnhk-page")):
        err_hit, res_hit = await _call_tool(
            server,
            "cnhk_filings",
            {
                "action": "search",
                "symbol_or_code": "700.HK",
                "market": "HK",
                "query": "业绩公告",
            },
        )
        assert err_hit is False
        assert res_hit["count"] == 1
        assert res_hit["filings"][0]["title"] == target_row["title"]
        assert res_hit["has_more"] is True
        assert res_hit["pagination_complete"] is False
        assert mock_client.call_tool.await_args_list[0].args[2]["limit"] == 100

        err_zero, res_zero = await _call_tool(
            server,
            "cnhk_filings",
            {
                "action": "search",
                "symbol_or_code": "700.HK",
                "market": "HK",
                "query": "未查完的关键词",
            },
        )
        assert err_zero is False
        assert res_zero["filings"] == []
        assert res_zero["count"] == 0
        assert res_zero["has_more"] is True
        assert res_zero["pagination_complete"] is False
