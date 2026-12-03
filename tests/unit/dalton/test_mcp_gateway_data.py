"""Unit tests for MCP gateway Step 3: research client, 8 core data tools, and Everflow extra plugin."""

from __future__ import annotations

import contextlib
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


@pytest.mark.asyncio
async def test_research_host_timeout_returns_structured_timeout_error(
    patched_guards: tuple[_FakeRedisClient, list[dict[str, Any]]],
) -> None:
    """Upstream httpx.TimeoutException is converted to structured CallToolResult(isError=True)."""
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
