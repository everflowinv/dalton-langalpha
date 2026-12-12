"""Unit tests for MCP gateway Step 2 (remaining 4 agent tools):
create_workspace, write_workspace_file, run_company_model, get_earnings_calendar.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from mcp.types import CallToolResult
from harness.core.sandbox.sandbox import Sandbox

from src.dalton.mcp_gateway import agent_tools_more, guards, server as mcp_server_mod
from src.dalton.workspace_write_guard import resolved_write_check
from src.server.auth.oauth_resource import OAuthPrincipal
from src.server.database.workspace_names import WorkspaceNameTaken
from src.server.dependencies.principal import Principal
from src.server.models.calendar import EarningsCalendarResponse, EarningsEvent
from src.server.models.chat import ChatRequest
from src.server.services import account as account_service
from src.server.services import membership as membership_service
from src.server.services import workspace_files as workspace_files_service
from src.server.services.shared_workspaces.access import Access

REPO_ROOT = Path(__file__).resolve().parents[3]

EXPECTED_MORE_TOOLS: frozenset[str] = frozenset(
    {
        "create_workspace",
        "write_workspace_file",
        "run_company_model",
        "get_earnings_calendar",
    }
)


# ---------------------------------------------------------------------------
# Helpers (Fake Redis & Context Binder)
# ---------------------------------------------------------------------------


class _FakeRedisClient:
    """Minimal async Redis double supporting INCR/EXPIRE/SET NX/GET/SETEX/DELETE."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.store: dict[str, Any] = {}
        self.ttls: dict[str, int] = {}

    async def incr(self, key: str) -> int:
        if self.fail:
            raise ConnectionError("redis unreachable")
        val = int(self.store.get(key, 0)) + 1
        self.store[key] = val
        return val

    async def expire(self, key: str, ttl: int) -> bool:
        if self.fail:
            raise ConnectionError("redis unreachable")
        self.ttls[key] = ttl
        return True

    async def set(
        self,
        key: str,
        value: str,
        *,
        nx: bool = False,
        ex: int | None = None,
    ) -> bool:
        if self.fail:
            raise ConnectionError("redis unreachable")
        if nx and key in self.store:
            return False
        self.store[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def setex(self, key: str, ttl: int, value: str) -> bool:
        if self.fail:
            raise ConnectionError("redis unreachable")
        self.store[key] = value
        self.ttls[key] = ttl
        return True

    async def get(self, key: str) -> Any:
        if self.fail:
            raise ConnectionError("redis unreachable")
        return self.store.get(key)

    async def delete(self, key: str) -> int:
        if self.fail:
            raise ConnectionError("redis unreachable")
        return 1 if self.store.pop(key, None) is not None else 0


class _FakeCacheWrapper:
    def __init__(self, client: _FakeRedisClient | None, *, enabled: bool = True) -> None:
        self.enabled = enabled
        self.client = client

    async def release_lock(self, key: str, token: str) -> None:
        if not self.enabled or not self.client or self.client.fail:
            return
        if self.client.store.get(key) == token:
            self.client.store.pop(key, None)


def _bind_principal(
    *,
    user_id: str = "ext-user-1",
    scopes: tuple[str, ...] = (
        "agent:read",
        "agent:run",
        "workspace:write",
        "data:read",
    ),
    client_id: str = "https://client.example/mcp.json",
    grant_id: str | None = None,
) -> tuple[Any, Any]:
    principal = Principal(
        user_id=user_id,
        auth="oauth",
        client_id=client_id,
        scopes=scopes,
    )
    p_tok = mcp_server_mod._current_principal.set(principal)
    g_tok = mcp_server_mod._current_grant_id.set(grant_id or str(uuid4()))
    return p_tok, g_tok


def _unbind_principal(tokens: tuple[Any, Any]) -> None:
    p_tok, g_tok = tokens
    mcp_server_mod._current_principal.reset(p_tok)
    mcp_server_mod._current_grant_id.reset(g_tok)


def _decode_result(result: CallToolResult) -> dict[str, Any]:
    if isinstance(result.structured_content, dict):
        return result.structured_content
    assert result.content, "Expected non-empty content blocks"
    return json.loads(result.content[0].text)  # type: ignore[union-attr]


@pytest.fixture
def mcp_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Wire fake Redis, external tier default, public URL, and autospec audit writer."""
    fake_redis = _FakeRedisClient()
    cache = _FakeCacheWrapper(fake_redis, enabled=True)

    monkeypatch.setenv("DALTON_PUBLIC_URL", "https://dalton.example.com")
    monkeypatch.setattr(guards, "get_cache_client", lambda: cache)
    monkeypatch.setattr(agent_tools_more, "get_cache_client", lambda: cache)

    tier_mock = create_autospec(guards.get_user_tier, spec_set=True, return_value="external")
    monkeypatch.setattr(guards, "get_user_tier", tier_mock)

    open_runs_mock = create_autospec(
        guards.tl_db.open_runs_of_user, spec_set=True, return_value=[]
    )
    monkeypatch.setattr(guards.tl_db, "open_runs_of_user", open_runs_mock)

    open_execs_mock = create_autospec(
        guards._open_automation_executions_of_user, spec_set=True, return_value=[]
    )
    monkeypatch.setattr(guards, "_open_automation_executions_of_user", open_execs_mock)

    audit_records: list[dict[str, Any]] = []

    async def _capture_audit(record: dict[str, Any]) -> None:
        audit_records.append(record)

    audit_mock = create_autospec(
        guards._write_audit_log_row, spec_set=True, side_effect=_capture_audit
    )
    monkeypatch.setattr(guards, "_write_audit_log_row", audit_mock)

    server = mcp_server_mod.create_mcp_server()
    return {
        "server": server,
        "redis": fake_redis,
        "cache": cache,
        "tier_mock": tier_mock,
        "open_runs_mock": open_runs_mock,
        "audit_mock": audit_mock,
        "audit_records": audit_records,
    }


# ---------------------------------------------------------------------------
# 1. Registration, Annotations, Scopes & Separation Principle
# ---------------------------------------------------------------------------


class TestRegistrationAndScopes:
    @pytest.mark.asyncio
    async def test_registers_4_more_tools_with_readonly_annotations_and_vendor_neutrality(
        self, mcp_env: dict[str, Any]
    ) -> None:
        server = mcp_env["server"]
        tools = await server.list_tools()
        by_name = {t.name: t for t in tools}

        assert EXPECTED_MORE_TOOLS.issubset(by_name.keys())
        for name in EXPECTED_MORE_TOOLS:
            tool = by_name[name]
            assert tool.annotations is not None
            assert tool.annotations.read_only_hint is True, f"{name} must set readOnlyHint=True"
            assert tool.annotations.destructive_hint is False, f"{name} must set destructiveHint=False"
            wire = tool.annotations.model_dump(by_alias=True)
            assert wire["readOnlyHint"] is True
            assert wire["destructiveHint"] is False
            desc_lower = (tool.description or "").lower()
            for forbidden in ("chatgpt", "openai", "everflow", "alphaengine", "guidepoint"):
                assert forbidden not in desc_lower, f"Vendor term {forbidden!r} leaked in {name}"

        src_text = (
            REPO_ROOT / "src" / "dalton" / "mcp_gateway" / "agent_tools_more.py"
        ).read_text(encoding="utf-8").lower()
        for forbidden in ("everflow", "chatgpt", "alphaengine", "guidepoint"):
            assert forbidden not in src_text

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool_name", "args", "granted_scopes"),
        [
            ("create_workspace", {"name": "NVDA"}, ("agent:read", "agent:run")),
            (
                "write_workspace_file",
                {"workspace_id": str(uuid4()), "path": "notes/a.md", "content": "hi"},
                ("agent:read", "agent:run"),
            ),
            (
                "run_company_model",
                {"workspace_id": str(uuid4()), "ticker": "NVDA"},
                ("agent:read", "workspace:write"),
            ),
            (
                "get_earnings_calendar",
                {"scope": "watchlist"},
                ("workspace:write", "agent:run"),
            ),
        ],
    )
    async def test_scope_enforcement_rejects_missing_scope(
        self,
        mcp_env: dict[str, Any],
        tool_name: str,
        args: dict[str, Any],
        granted_scopes: tuple[str, ...],
    ) -> None:
        tokens = _bind_principal(user_id="ext-user-1", scopes=granted_scopes)
        try:
            res = await mcp_env["server"].call_tool(tool_name, args)
        finally:
            _unbind_principal(tokens)

        assert res.is_error is True
        body = _decode_result(res)
        assert body["error"] == "insufficient_scope"


# ---------------------------------------------------------------------------
# 2. create_workspace (web creation, quota, same-name conflict, external)
# ---------------------------------------------------------------------------


class TestCreateWorkspace:
    @pytest.mark.asyncio
    async def test_create_workspace_delegates_to_web_logic_for_external_user(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        new_ws_id = str(uuid4())
        find_mock = create_autospec(
            agent_tools_more.ws_db.find_workspace_by_name_key,
            spec_set=True,
            return_value=None,
        )
        create_web_mock = create_autospec(
            agent_tools_more.create_workspace_for_web,
            spec_set=True,
            return_value={
                "workspace_id": new_ws_id,
                "user_id": "ext-user-1",
                "name": "NVDA Deep Dive",
                "status": "stopped",
            },
        )
        gating_mock = create_autospec(
            agent_tools_more.platform_client.platform_gating_active,
            spec_set=True,
            return_value=False,
        )
        monkeypatch.setattr(agent_tools_more.ws_db, "find_workspace_by_name_key", find_mock)
        monkeypatch.setattr(agent_tools_more, "create_workspace_for_web", create_web_mock)
        monkeypatch.setattr(
            agent_tools_more.platform_client, "platform_gating_active", gating_mock
        )

        tokens = _bind_principal(user_id="ext-user-1", scopes=("workspace:write",))
        try:
            res = await mcp_env["server"].call_tool(
                "create_workspace",
                {"name": "NVDA Deep Dive", "description": "Semiconductor coverage"},
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is False
        body = _decode_result(res)
        assert body["workspace_id"] == new_ws_id
        assert body["name"] == "NVDA Deep Dive"
        assert body["status"] == "stopped"
        assert body["created"] is True
        assert body["dalton_url"] == f"https://dalton.example.com/chat?workspace={new_ws_id}"

        create_web_mock.assert_awaited_once()
        call_kwargs = create_web_mock.await_args.kwargs
        assert call_kwargs["principal"].user_id == "ext-user-1"
        assert call_kwargs["request"].name == "NVDA Deep Dive"
        assert call_kwargs["request"].description == "Semiconductor coverage"
        assert call_kwargs["request"].skip_coverage_suggestion is True

    @pytest.mark.asyncio
    async def test_create_workspace_conflicts_with_existing_workspace_id_and_created_false(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        existing_ws_id = str(uuid4())
        now = datetime.now(timezone.utc)
        find_mock = create_autospec(
            agent_tools_more.ws_db.find_workspace_by_name_key,
            spec_set=True,
            return_value={"workspace_id": existing_ws_id, "name": "AAPL"},
        )
        get_ws_mock = create_autospec(
            agent_tools_more.ws_db.get_workspace,
            spec_set=True,
            return_value={
                "workspace_id": existing_ws_id,
                "user_id": "ext-user-1",
                "name": "AAPL",
                "status": "running",
                "created_at": now - timedelta(seconds=30),
            },
        )
        has_threads_mock = create_autospec(
            agent_tools_more.conv_db.user_has_threads_in_workspace, spec_set=True
        )
        ws_threads_mock = create_autospec(
            agent_tools_more.conv_db.get_workspace_threads, spec_set=True
        )
        files_mock = create_autospec(
            agent_tools_more.workspace_files_crud.list_workspace_files, spec_set=True
        )
        create_web_mock = create_autospec(
            agent_tools_more.create_workspace_for_web, spec_set=True
        )
        monkeypatch.setattr(agent_tools_more.ws_db, "find_workspace_by_name_key", find_mock)
        monkeypatch.setattr(agent_tools_more.ws_db, "get_workspace", get_ws_mock)
        monkeypatch.setattr(
            agent_tools_more.conv_db, "user_has_threads_in_workspace", has_threads_mock
        )
        monkeypatch.setattr(
            agent_tools_more.conv_db, "get_workspace_threads", ws_threads_mock
        )
        monkeypatch.setattr(
            agent_tools_more.workspace_files_crud, "list_workspace_files", files_mock
        )
        monkeypatch.setattr(agent_tools_more, "create_workspace_for_web", create_web_mock)

        tokens = _bind_principal(user_id="ext-user-1", scopes=("workspace:write",))
        try:
            res = await mcp_env["server"].call_tool("create_workspace", {"name": "aapl"})
        finally:
            _unbind_principal(tokens)

        assert res.is_error is True
        body = _decode_result(res)
        assert body["error"] == "conflict"
        assert body["retryable"] is False
        assert body["workspace_id"] == existing_ws_id
        assert body["name"] == "AAPL"
        assert body["created"] is False
        assert body["dalton_url"] == f"https://dalton.example.com/chat?workspace={existing_ws_id}"
        has_threads_mock.assert_not_called()
        ws_threads_mock.assert_not_called()
        files_mock.assert_not_called()
        create_web_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_create_workspace_description_documents_same_name_conflict(
        self, mcp_env: dict[str, Any]
    ) -> None:
        tools = await mcp_env["server"].list_tools()
        tool = next(t for t in tools if t.name == "create_workspace")
        desc = tool.description or ""
        assert "conflict" in desc
        assert "workspace_id" in desc
        assert "created=false" in desc
        assert "幂等复用" not in desc

    @pytest.mark.asyncio
    async def test_create_workspace_enforces_quota_on_first_computer_allocation(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        find_mock = create_autospec(
            agent_tools_more.ws_db.find_workspace_by_name_key,
            spec_set=True,
            return_value=None,
        )
        gating_mock = create_autospec(
            agent_tools_more.platform_client.platform_gating_active,
            spec_set=True,
            return_value=True,
        )
        primary_mock = create_autospec(
            agent_tools_more.get_primary_computer,
            spec_set=True,
            return_value=None,
        )
        quota_mock = create_autospec(
            agent_tools_more.enforce_computer_count,
            spec_set=True,
            side_effect=HTTPException(status_code=429, detail={"message": "quota exceeded"}),
        )
        create_web_mock = create_autospec(
            agent_tools_more.create_workspace_for_web, spec_set=True
        )
        monkeypatch.setattr(agent_tools_more.ws_db, "find_workspace_by_name_key", find_mock)
        monkeypatch.setattr(
            agent_tools_more.platform_client, "platform_gating_active", gating_mock
        )
        monkeypatch.setattr(agent_tools_more, "get_primary_computer", primary_mock)
        monkeypatch.setattr(agent_tools_more, "enforce_computer_count", quota_mock)
        monkeypatch.setattr(agent_tools_more, "create_workspace_for_web", create_web_mock)

        tokens = _bind_principal(user_id="ext-user-1", scopes=("workspace:write",))
        try:
            res = await mcp_env["server"].call_tool("create_workspace", {"name": "TSLA"})
        finally:
            _unbind_principal(tokens)

        assert res.is_error is True
        body = _decode_result(res)
        assert body["error"] == "rate_limited"
        create_web_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_create_workspace_race_workspace_name_taken_returns_conflict_with_existing_id(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        raced_ws_id = str(uuid4())
        now = datetime.now(timezone.utc)
        find_mock = create_autospec(
            agent_tools_more.ws_db.find_workspace_by_name_key,
            spec_set=True,
            side_effect=[None, {"workspace_id": raced_ws_id, "name": "GOOG"}],
        )
        get_ws_mock = create_autospec(
            agent_tools_more.ws_db.get_workspace,
            spec_set=True,
            return_value={
                "workspace_id": raced_ws_id,
                "user_id": "ext-user-1",
                "name": "GOOG",
                "status": "running",
                "created_at": now,
            },
        )
        gating_mock = create_autospec(
            agent_tools_more.platform_client.platform_gating_active,
            spec_set=True,
            return_value=False,
        )
        create_web_mock = create_autospec(
            agent_tools_more.create_workspace_for_web,
            spec_set=True,
            side_effect=WorkspaceNameTaken("GOOG", raced_ws_id),
        )
        monkeypatch.setattr(agent_tools_more.ws_db, "find_workspace_by_name_key", find_mock)
        monkeypatch.setattr(agent_tools_more.ws_db, "get_workspace", get_ws_mock)
        monkeypatch.setattr(
            agent_tools_more.platform_client, "platform_gating_active", gating_mock
        )
        monkeypatch.setattr(agent_tools_more, "create_workspace_for_web", create_web_mock)

        tokens = _bind_principal(user_id="ext-user-1", scopes=("workspace:write",))
        try:
            res = await mcp_env["server"].call_tool("create_workspace", {"name": "GOOG"})
        finally:
            _unbind_principal(tokens)

        assert res.is_error is True
        body = _decode_result(res)
        assert body["error"] == "conflict"
        assert body["retryable"] is False
        assert body["workspace_id"] == raced_ws_id
        assert body["name"] == "GOOG"
        assert body["created"] is False
        assert body["dalton_url"] == f"https://dalton.example.com/chat?workspace={raced_ws_id}"


# ---------------------------------------------------------------------------
# 3. write_workspace_file (permissions, traversal, .agents/, 512KB cap, audit)
# ---------------------------------------------------------------------------


class TestWriteWorkspaceFile:
    @pytest.mark.asyncio
    async def test_external_cannot_write_other_users_workspace(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ws_guard = create_autospec(
            agent_tools_more.require_workspace_access,
            spec_set=True,
            side_effect=HTTPException(status_code=404, detail="Workspace not found"),
        )
        crud_write = create_autospec(
            agent_tools_more.workspace_files_crud.write_workspace_file,
            spec_set=True,
        )
        monkeypatch.setattr(agent_tools_more, "require_workspace_access", ws_guard)
        monkeypatch.setattr(
            agent_tools_more.workspace_files_crud, "write_workspace_file", crud_write
        )

        other_ws_id = str(uuid4())
        tokens = _bind_principal(user_id="ext-user-1", scopes=("workspace:write",))
        try:
            res = await mcp_env["server"].call_tool(
                "write_workspace_file",
                {"workspace_id": other_ws_id, "path": "notes/thesis.md", "content": "hello"},
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is True
        body = _decode_result(res)
        assert body["error"] == "not_found"
        ws_guard.assert_awaited_once_with(
            other_ws_id, "ext-user-1", channel="web", need="write"
        )
        crud_write.assert_not_called()

    @pytest.mark.asyncio
    async def test_readonly_colleague_workspace_write_is_forbidden(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ws_guard = create_autospec(
            agent_tools_more.require_workspace_access,
            spec_set=True,
            side_effect=HTTPException(status_code=403, detail="Forbidden"),
        )
        crud_write = create_autospec(
            agent_tools_more.workspace_files_crud.write_workspace_file,
            spec_set=True,
        )
        monkeypatch.setattr(agent_tools_more, "require_workspace_access", ws_guard)
        monkeypatch.setattr(
            agent_tools_more.workspace_files_crud, "write_workspace_file", crud_write
        )

        tokens = _bind_principal(user_id="internal-user-1", scopes=("workspace:write",))
        try:
            res = await mcp_env["server"].call_tool(
                "write_workspace_file",
                {"workspace_id": str(uuid4()), "path": "notes/a.md", "content": "x"},
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is True
        body = _decode_result(res)
        assert body["error"] == "forbidden"
        crud_write.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("bad_path", "expected_error"),
        [
            ("../secret.txt", "invalid_argument"),
            ("notes/../../etc/passwd", "invalid_argument"),
            ("/etc/passwd", "invalid_argument"),
            ("~/notes.md", "invalid_argument"),
            ("C:/windows/win.ini", "invalid_argument"),
            ("notes\\evil.md", "invalid_argument"),
            ("notes/", "invalid_argument"),
            (".", "invalid_argument"),
            (".agents/skills/hack.md", "forbidden"),
            ("./.agents/config.json", "forbidden"),
            (".AGENTS/threads/a.log", "forbidden"),
            ("sub/.agents/foo.md", "forbidden"),
            ("_internal/state.json", "forbidden"),
        ],
    )
    async def test_rejects_traversal_absolute_and_agents_system_paths(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        bad_path: str,
        expected_error: str,
    ) -> None:
        crud_write = create_autospec(
            agent_tools_more.workspace_files_crud.write_workspace_file,
            spec_set=True,
        )
        monkeypatch.setattr(
            agent_tools_more.workspace_files_crud, "write_workspace_file", crud_write
        )

        tokens = _bind_principal(user_id="ext-user-1", scopes=("workspace:write",))
        try:
            res = await mcp_env["server"].call_tool(
                "write_workspace_file",
                {"workspace_id": str(uuid4()), "path": bad_path, "content": "data"},
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is True
        body = _decode_result(res)
        assert body["error"] == expected_error
        crud_write.assert_not_called()

    @pytest.mark.asyncio
    async def test_rejects_content_over_512kb_utf8_bytes(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        crud_write = create_autospec(
            agent_tools_more.workspace_files_crud.write_workspace_file,
            spec_set=True,
        )
        monkeypatch.setattr(
            agent_tools_more.workspace_files_crud, "write_workspace_file", crud_write
        )

        # CJK chars are 3 UTF-8 bytes each: 175_000 chars = 525_000 bytes > 524_288 (512 KB).
        oversized_cjk = "研" * 175_000
        assert len(oversized_cjk.encode("utf-8")) > agent_tools_more.MAX_MCP_WRITE_BYTES

        tokens = _bind_principal(user_id="ext-user-1", scopes=("workspace:write",))
        try:
            res = await mcp_env["server"].call_tool(
                "write_workspace_file",
                {
                    "workspace_id": str(uuid4()),
                    "path": "notes/large.md",
                    "content": oversized_cjk,
                },
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is True
        body = _decode_result(res)
        assert body["error"] == "payload_too_large"
        crud_write.assert_not_called()

    @pytest.mark.asyncio
    async def test_write_success_and_audit_logs_only_bytes_and_sha256(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ws_id = str(uuid4())
        secret_body = "CONFIDENTIAL_THESIS_BODY_XYZ_98765"
        expected_bytes = len(secret_body.encode("utf-8"))
        expected_sha = hashlib.sha256(secret_body.encode("utf-8")).hexdigest()

        ws_row = {
            "workspace_id": ws_id,
            "user_id": "ext-user-1",
            "status": "running",
            "dir_name": "ws-1",
            "computer_root_dir": "/workspace",
        }
        ws_guard = create_autospec(
            agent_tools_more.require_workspace_access,
            spec_set=True,
            return_value=ws_row,
        )
        observed_check: list[Any] = []

        async def _capture_crud_write(
            workspace_id: str,
            x_user_id: str,
            path: str = "",
            body: Any = None,
        ) -> dict[str, Any]:
            observed_check.append(resolved_write_check.get())
            return {
                "workspace_id": workspace_id,
                "path": path,
                "size": expected_bytes,
                "version": "v1",
            }

        crud_write = create_autospec(
            agent_tools_more.workspace_files_crud.write_workspace_file,
            spec_set=True,
            side_effect=_capture_crud_write,
        )
        monkeypatch.setattr(agent_tools_more, "require_workspace_access", ws_guard)
        monkeypatch.setattr(
            agent_tools_more.workspace_files_crud, "write_workspace_file", crud_write
        )

        assert resolved_write_check.get() is None
        tokens = _bind_principal(user_id="ext-user-1", scopes=("workspace:write",))
        try:
            res = await mcp_env["server"].call_tool(
                "write_workspace_file",
                {
                    "workspace_id": ws_id,
                    "path": "./notes/thesis.md",
                    "content": secret_body,
                },
            )
        finally:
            _unbind_principal(tokens)

        await guards.flush_audit_tasks()

        assert res.is_error is False
        assert observed_check == [agent_tools_more._validate_resolved_write_path]
        assert resolved_write_check.get() is None

        body = _decode_result(res)
        assert body["workspace_id"] == ws_id
        assert body["path"] == "notes/thesis.md"
        assert body["bytes_written"] == expected_bytes
        assert body["updated_at"]
        assert body["dalton_url"] == (
            f"https://dalton.example.com/chat?workspace={ws_id}&file=notes/thesis.md"
        )

        crud_write.assert_awaited_once()
        assert crud_write.await_args.kwargs["path"] == "notes/thesis.md"
        assert crud_write.await_args.kwargs["body"].content == secret_body

        # Audit record must contain only bytes + sha256, never raw file content.
        assert len(mcp_env["audit_records"]) == 1
        args_summary = mcp_env["audit_records"][0]["args_summary"]
        assert args_summary["content_bytes"] == expected_bytes
        assert args_summary["content_sha256"] == expected_sha
        assert secret_body not in json.dumps(args_summary)
        assert "content" not in args_summary

    @pytest.mark.asyncio
    async def test_write_resets_resolved_write_check_after_route_error(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ws_id = str(uuid4())
        ws_guard = create_autospec(
            agent_tools_more.require_workspace_access,
            spec_set=True,
            return_value={"workspace_id": ws_id, "user_id": "ext-user-1", "status": "running"},
        )
        observed_check: list[Any] = []

        async def _failing_crud_write(
            workspace_id: str,
            x_user_id: str,
            path: str = "",
            body: Any = None,
        ) -> dict[str, Any]:
            observed_check.append(resolved_write_check.get())
            raise HTTPException(status_code=409, detail="file_changed")

        crud_write = create_autospec(
            agent_tools_more.workspace_files_crud.write_workspace_file,
            spec_set=True,
            side_effect=_failing_crud_write,
        )
        monkeypatch.setattr(agent_tools_more, "require_workspace_access", ws_guard)
        monkeypatch.setattr(
            agent_tools_more.workspace_files_crud, "write_workspace_file", crud_write
        )

        assert resolved_write_check.get() is None
        tokens = _bind_principal(user_id="ext-user-1", scopes=("workspace:write",))
        try:
            res = await mcp_env["server"].call_tool(
                "write_workspace_file",
                {"workspace_id": ws_id, "path": "notes/a.md", "content": "hi"},
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is True
        assert observed_check == [agent_tools_more._validate_resolved_write_path]
        assert resolved_write_check.get() is None

    @pytest.mark.asyncio
    async def test_owner_symlink_pointing_into_agents_dir_is_rejected(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ws_id = str(uuid4())
        owner_id = "ext-user-1"
        ws_row = {
            "workspace_id": ws_id,
            "user_id": owner_id,
            "status": "running",
            "dir_name": "ws-owner",
            "computer_root_dir": "/workspace",
        }
        ws_guard = create_autospec(
            agent_tools_more.require_workspace_access,
            spec_set=True,
            return_value=ws_row,
        )
        reached_mock = create_autospec(
            agent_tools_more.workspace_files_crud.reached_workspace_on_computer,
            spec_set=True,
            return_value=(ws_row, Access(owner_id)),
        )
        sandbox_double = create_autospec(Sandbox, instance=True, spec_set=True)
        sandbox_double.validate_path.return_value = True

        @contextlib.asynccontextmanager
        async def _fake_acquire(workspace_id: str, user_id: str, cause: Any = "files"):
            assert workspace_id == ws_id
            assert user_id == owner_id
            yield sandbox_double, ws_row

        acquire_mock = create_autospec(
            agent_tools_more.workspace_files_crud.acquire_sandbox_to_change,
            spec_set=True,
            side_effect=_fake_acquire,
        )
        # Ordinary-looking symlink `notes/harmless.md` resolves inside workspace to `.agents/skills/pwn.md`.
        contained_mock = create_autospec(
            workspace_files_service.contained_sandbox_path,
            spec_set=True,
            return_value="/workspace/ws-owner/.agents/skills/pwn.md",
        )
        monkeypatch.setattr(agent_tools_more, "require_workspace_access", ws_guard)
        monkeypatch.setattr(
            agent_tools_more.workspace_files_crud,
            "reached_workspace_on_computer",
            reached_mock,
        )
        monkeypatch.setattr(
            agent_tools_more.workspace_files_crud,
            "acquire_sandbox_to_change",
            acquire_mock,
        )
        monkeypatch.setattr(
            workspace_files_service, "contained_sandbox_path", contained_mock
        )

        tokens = _bind_principal(user_id=owner_id, scopes=("workspace:write",))
        try:
            res = await mcp_env["server"].call_tool(
                "write_workspace_file",
                {
                    "workspace_id": ws_id,
                    "path": "notes/harmless.md",
                    "content": "injected skill",
                },
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is True
        body = _decode_result(res)
        assert body["error"] == "forbidden"
        sandbox_double.awrite_file_text_guarded.assert_not_called()
        assert resolved_write_check.get() is None

    @pytest.mark.asyncio
    async def test_symlink_pointing_to_workspace_root_returns_invalid_argument(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ws_id = str(uuid4())
        owner_id = "ext-user-1"
        ws_row = {
            "workspace_id": ws_id,
            "user_id": owner_id,
            "status": "running",
            "dir_name": "ws-owner",
            "computer_root_dir": "/workspace",
        }
        ws_guard = create_autospec(
            agent_tools_more.require_workspace_access,
            spec_set=True,
            return_value=ws_row,
        )
        reached_mock = create_autospec(
            agent_tools_more.workspace_files_crud.reached_workspace_on_computer,
            spec_set=True,
            return_value=(ws_row, Access(owner_id)),
        )
        sandbox_double = create_autospec(Sandbox, instance=True, spec_set=True)
        sandbox_double.validate_path.return_value = True
        # Matches real split-computer virtualize_path when canonical target equals work_dir.
        sandbox_double.virtualize_path.return_value = "/ws-owner"

        @contextlib.asynccontextmanager
        async def _fake_acquire(workspace_id: str, user_id: str, cause: Any = "files"):
            yield sandbox_double, ws_row

        acquire_mock = create_autospec(
            agent_tools_more.workspace_files_crud.acquire_sandbox_to_change,
            spec_set=True,
            side_effect=_fake_acquire,
        )
        contained_mock = create_autospec(
            workspace_files_service.contained_sandbox_path,
            spec_set=True,
            return_value="/workspace/ws-owner",
        )
        monkeypatch.setattr(agent_tools_more, "require_workspace_access", ws_guard)
        monkeypatch.setattr(
            agent_tools_more.workspace_files_crud,
            "reached_workspace_on_computer",
            reached_mock,
        )
        monkeypatch.setattr(
            agent_tools_more.workspace_files_crud,
            "acquire_sandbox_to_change",
            acquire_mock,
        )
        monkeypatch.setattr(
            workspace_files_service, "contained_sandbox_path", contained_mock
        )

        tokens = _bind_principal(user_id=owner_id, scopes=("workspace:write",))
        try:
            res = await mcp_env["server"].call_tool(
                "write_workspace_file",
                {
                    "workspace_id": ws_id,
                    "path": "notes/root-link.md",
                    "content": "should not target root",
                },
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is True
        body = _decode_result(res)
        assert body["error"] == "invalid_argument"
        sandbox_double.awrite_file_text_guarded.assert_not_called()
        assert resolved_write_check.get() is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("resolved_abs", "expected_rel"),
        [
            ("/workspace/ws-owner/ leading.md", " leading.md"),
            ("/workspace/ws-owner/notes/ leading.md", "notes/ leading.md"),
            ("/workspace/ws-owner/ .agents/draft.md", " .agents/draft.md"),
        ],
    )
    async def test_resolved_path_preserves_leading_spaces_without_stripping(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        resolved_abs: str,
        expected_rel: str,
    ) -> None:
        ws_id = str(uuid4())
        owner_id = "ext-user-1"
        ws_row = {
            "workspace_id": ws_id,
            "user_id": owner_id,
            "status": "running",
            "dir_name": "ws-owner",
            "computer_root_dir": "/workspace",
        }
        ws_guard = create_autospec(
            agent_tools_more.require_workspace_access,
            spec_set=True,
            return_value=ws_row,
        )
        reached_mock = create_autospec(
            agent_tools_more.workspace_files_crud.reached_workspace_on_computer,
            spec_set=True,
            return_value=(ws_row, Access(owner_id)),
        )
        sandbox_double = create_autospec(Sandbox, instance=True, spec_set=True)
        sandbox_double.validate_path.return_value = True
        sandbox_double.awrite_file_text_guarded.return_value = "5 1700000000 1700000000 12345"

        @contextlib.asynccontextmanager
        async def _fake_acquire(workspace_id: str, user_id: str, cause: Any = "files"):
            yield sandbox_double, ws_row

        acquire_mock = create_autospec(
            agent_tools_more.workspace_files_crud.acquire_sandbox_to_change,
            spec_set=True,
            side_effect=_fake_acquire,
        )
        contained_mock = create_autospec(
            workspace_files_service.contained_sandbox_path,
            spec_set=True,
            return_value=resolved_abs,
        )
        keep_updated_mock = create_autospec(
            agent_tools_more.workspace_files_crud.keep_updated_after_change,
            spec_set=True,
        )
        monkeypatch.setattr(agent_tools_more, "require_workspace_access", ws_guard)
        monkeypatch.setattr(
            agent_tools_more.workspace_files_crud,
            "reached_workspace_on_computer",
            reached_mock,
        )
        monkeypatch.setattr(
            agent_tools_more.workspace_files_crud,
            "acquire_sandbox_to_change",
            acquire_mock,
        )
        monkeypatch.setattr(
            workspace_files_service, "contained_sandbox_path", contained_mock
        )
        monkeypatch.setattr(
            agent_tools_more.workspace_files_crud,
            "keep_updated_after_change",
            keep_updated_mock,
        )

        tokens = _bind_principal(user_id=owner_id, scopes=("workspace:write",))
        try:
            res = await mcp_env["server"].call_tool(
                "write_workspace_file",
                {
                    "workspace_id": ws_id,
                    "path": "notes/link.md",
                    "content": "hello",
                },
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is False
        body = _decode_result(res)
        assert body["path"] == expected_rel
        sandbox_double.awrite_file_text_guarded.assert_awaited_once()
        assert sandbox_double.awrite_file_text_guarded.await_args.args[0] == resolved_abs
        assert resolved_write_check.get() is None


# ---------------------------------------------------------------------------
# 4. run_company_model (isolation, UUID5 ChatRequest validation, idempotency)
# ---------------------------------------------------------------------------


class TestRunCompanyModel:
    @pytest.mark.asyncio
    async def test_external_cannot_run_company_model_on_others_workspace(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ws_guard = create_autospec(
            agent_tools_more.require_workspace_access,
            spec_set=True,
            side_effect=HTTPException(status_code=404, detail="Workspace not found"),
        )
        create_thread_mock = create_autospec(
            agent_tools_more.conv_db.create_thread, spec_set=True
        )
        dispatch_mock = create_autospec(
            agent_tools_more._dispatch_thread_message_asgi, spec_set=True
        )
        monkeypatch.setattr(agent_tools_more, "require_workspace_access", ws_guard)
        monkeypatch.setattr(agent_tools_more.conv_db, "create_thread", create_thread_mock)
        monkeypatch.setattr(
            agent_tools_more, "_dispatch_thread_message_asgi", dispatch_mock
        )

        tokens = _bind_principal(user_id="ext-user-1", scopes=("agent:run",))
        try:
            res = await mcp_env["server"].call_tool(
                "run_company_model",
                {"workspace_id": str(uuid4()), "ticker": "NVDA"},
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is True
        body = _decode_result(res)
        assert body["error"] == "not_found"
        create_thread_mock.assert_not_called()
        dispatch_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_rejects_home_workspace_for_modeling(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home_ws_id = str(uuid4())
        ws_guard = create_autospec(
            agent_tools_more.require_workspace_access,
            spec_set=True,
            return_value={
                "workspace_id": home_ws_id,
                "user_id": "ext-user-1",
                "is_home": True,
                "name": "Home",
            },
        )
        monkeypatch.setattr(agent_tools_more, "require_workspace_access", ws_guard)

        tokens = _bind_principal(user_id="ext-user-1", scopes=("agent:run",))
        try:
            res = await mcp_env["server"].call_tool(
                "run_company_model",
                {"workspace_id": home_ws_id, "ticker": "NVDA"},
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is True
        body = _decode_result(res)
        assert body["error"] == "invalid_argument"

    @pytest.mark.asyncio
    async def test_duplicate_submission_returns_same_task_id_and_uuid5_passes_chat_request(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ws_id = str(uuid4())
        run_id = str(uuid4())
        captured_dispatches: list[dict[str, Any]] = []

        ws_guard = create_autospec(
            agent_tools_more.require_workspace_access,
            spec_set=True,
            return_value={
                "workspace_id": ws_id,
                "user_id": "ext-user-1",
                "name": "NVDA",
                "is_home": False,
            },
        )
        find_run_mock = create_autospec(
            agent_tools_more.tl_db.find_run_by_request_key,
            spec_set=True,
            return_value=None,
        )
        runs_by_id: dict[str, dict[str, Any]] = {}

        async def _fake_get_run(rid: str) -> dict[str, Any] | None:
            return runs_by_id.get(rid)

        get_run_mock = create_autospec(
            agent_tools_more.tl_db.get_run,
            spec_set=True,
            side_effect=_fake_get_run,
        )
        grant_mock = create_autospec(
            agent_tools_more._db_get_grant,
            spec_set=True,
            return_value={"client_name": "Remote Client"},
        )
        create_thread_mock = create_autospec(
            agent_tools_more.conv_db.create_thread, spec_set=True
        )

        async def _fake_dispatch(
            *,
            thread_id: str,
            workspace_id: str,
            user_id: str,
            prompt: str,
            request_key: str,
        ) -> tuple[int, dict[str, Any]]:
            captured_dispatches.append(
                {
                    "thread_id": thread_id,
                    "workspace_id": workspace_id,
                    "user_id": user_id,
                    "prompt": prompt,
                    "request_key": request_key,
                }
            )
            runs_by_id[run_id] = {
                "conversation_thread_id": thread_id,
                "conversation_response_id": run_id,
                "user_id": user_id,
            }
            return 202, {"thread_id": thread_id, "run_id": run_id}

        dispatch_mock = create_autospec(
            agent_tools_more._dispatch_thread_message_asgi,
            spec_set=True,
            side_effect=_fake_dispatch,
        )

        monkeypatch.setattr(agent_tools_more, "require_workspace_access", ws_guard)
        monkeypatch.setattr(
            agent_tools_more.tl_db, "find_run_by_request_key", find_run_mock
        )
        monkeypatch.setattr(agent_tools_more.tl_db, "get_run", get_run_mock)
        monkeypatch.setattr(agent_tools_more, "_db_get_grant", grant_mock)
        monkeypatch.setattr(agent_tools_more.conv_db, "create_thread", create_thread_mock)
        monkeypatch.setattr(
            agent_tools_more, "_dispatch_thread_message_asgi", dispatch_mock
        )

        tokens = _bind_principal(user_id="ext-user-1", scopes=("agent:run",))
        try:
            first = await mcp_env["server"].call_tool(
                "run_company_model",
                {
                    "workspace_id": ws_id,
                    "ticker": "nvda",
                    "mode": "update",
                    "thesis_notes": "Blackwell ramp accelerates FY27 DC revenue",
                    "idempotency_key": "nvda-fy27-v1",
                },
            )
            second = await mcp_env["server"].call_tool(
                "run_company_model",
                {
                    "workspace_id": ws_id,
                    "ticker": "NVDA",
                    "mode": "update",
                    "thesis_notes": "Blackwell ramp accelerates FY27 DC revenue",
                    "idempotency_key": "nvda-fy27-v1",
                },
            )
        finally:
            _unbind_principal(tokens)

        assert first.is_error is False
        assert second.is_error is False
        body1 = _decode_result(first)
        body2 = _decode_result(second)

        assert body1["deduplicated"] is False
        assert body2["deduplicated"] is True
        assert body2["task_id"] == body1["task_id"]
        assert body2["run_id"] == body1["run_id"] == run_id
        assert body1["role"] == "analyst"
        assert body1["ticker"] == "NVDA"
        assert body1["mode"] == "update"
        assert body1["status"] == "running"
        assert body1["dalton_url"] == f"https://dalton.example.com/chat/{body1['task_id']}"
        assert create_thread_mock.await_count == 1
        assert dispatch_mock.await_count == 1

        dispatched = captured_dispatches[0]
        assert dispatched["thread_id"] == body1["task_id"]
        assert "/dalton-model NVDA" in dispatched["prompt"]
        assert "company-model" in dispatched["prompt"]
        assert "Blackwell ramp" in dispatched["prompt"]

        # Verify request_key is UUID5 and passes ChatRequest Pydantic validation.
        rk = dispatched["request_key"]
        parsed_uuid = UUID(rk)
        assert parsed_uuid.version == 5
        validated = ChatRequest(
            workspace_id=ws_id,
            messages=[{"role": "user", "content": dispatched["prompt"]}],
            request_key=rk,
        )
        assert validated.request_key == str(parsed_uuid)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status_code", "expected_error", "deletes"),
        [
            (429, "rate_limited", True),
            (500, "dispatch_failed", True),
            (409, "conflict", False),
        ],
    )
    async def test_refused_dispatch_removes_empty_thread_and_maps_error(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        status_code: int,
        expected_error: str,
        deletes: bool,
    ) -> None:
        ws_id = str(uuid4())
        created: list[dict[str, Any]] = []

        async def _capture_thread(**kwargs: Any) -> dict[str, Any]:
            created.append(kwargs)
            return {"conversation_thread_id": kwargs["conversation_thread_id"]}

        monkeypatch.setattr(
            agent_tools_more,
            "require_workspace_access",
            create_autospec(
                agent_tools_more.require_workspace_access,
                spec_set=True,
                return_value={"workspace_id": ws_id, "user_id": "ext-user-1", "is_home": False},
            ),
        )
        monkeypatch.setattr(
            agent_tools_more.tl_db,
            "find_run_by_request_key",
            create_autospec(
                agent_tools_more.tl_db.find_run_by_request_key,
                spec_set=True,
                return_value=None,
            ),
        )
        monkeypatch.setattr(
            agent_tools_more,
            "_db_get_grant",
            create_autospec(agent_tools_more._db_get_grant, spec_set=True, return_value=None),
        )
        monkeypatch.setattr(
            agent_tools_more.conv_db,
            "create_thread",
            create_autospec(
                agent_tools_more.conv_db.create_thread,
                spec_set=True,
                side_effect=_capture_thread,
            ),
        )
        delete_mock = create_autospec(
            agent_tools_more.conv_db.delete_unused_thread, spec_set=True, return_value=True
        )
        monkeypatch.setattr(agent_tools_more.conv_db, "delete_unused_thread", delete_mock)
        monkeypatch.setattr(
            agent_tools_more,
            "_dispatch_thread_message_asgi",
            create_autospec(
                agent_tools_more._dispatch_thread_message_asgi,
                spec_set=True,
                return_value=(status_code, {"detail": "refused"}),
            ),
        )

        tokens = _bind_principal(user_id="ext-user-1", scopes=("agent:run",))
        try:
            res = await mcp_env["server"].call_tool(
                "run_company_model",
                {"workspace_id": ws_id, "ticker": "NVDA", "mode": "update"},
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is True
        assert _decode_result(res)["error"] == expected_error
        assert len(created) == 1
        if deletes:
            delete_mock.assert_awaited_once()
            assert delete_mock.await_args.args == (created[0]["conversation_thread_id"],)
            assert delete_mock.await_args.kwargs["request_key"]
        else:
            delete_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_implicit_idempotency_and_task_concurrency_limit(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ws_id = str(uuid4())
        existing_tid = str(uuid4())
        existing_rid = str(uuid4())

        # 1) External account hits active task concurrency cap (pinned at 2 here).
        monkeypatch.setitem(guards._TASK_MAX_CONCURRENT, "external", 2)
        mcp_env["open_runs_mock"].return_value = [{"id": "r1"}, {"id": "r2"}]
        tokens = _bind_principal(user_id="ext-user-1", scopes=("agent:run",))
        try:
            capped = await mcp_env["server"].call_tool(
                "run_company_model",
                {"workspace_id": ws_id, "ticker": "PDD", "mode": "audit"},
            )
        finally:
            _unbind_principal(tokens)

        assert capped.is_error is True
        assert _decode_result(capped)["error"] == "rate_limited"

        # 2) Clear concurrency and verify implicit normalized params hit Layer-2 DB dedup.
        mcp_env["open_runs_mock"].return_value = []
        ws_guard = create_autospec(
            agent_tools_more.require_workspace_access,
            spec_set=True,
            return_value={"workspace_id": ws_id, "user_id": "ext-user-1", "is_home": False},
        )
        expected_rk = agent_tools_more.compute_request_key_uuid5(
            user_id="ext-user-1",
            tool_name="run_company_model",
            idempotency_key=None,
            implicit_parts=(ws_id, "PDD", "audit", "check margin bridge"),
        )
        assert UUID(expected_rk).version == 5
        assert ChatRequest(workspace_id=ws_id, request_key=expected_rk).request_key == expected_rk

        find_run_mock = create_autospec(
            agent_tools_more.tl_db.find_run_by_request_key,
            spec_set=True,
            return_value={
                "conversation_thread_id": existing_tid,
                "conversation_response_id": existing_rid,
                "user_id": "ext-user-1",
            },
        )
        create_thread_mock = create_autospec(
            agent_tools_more.conv_db.create_thread, spec_set=True
        )
        monkeypatch.setattr(agent_tools_more, "require_workspace_access", ws_guard)
        monkeypatch.setattr(
            agent_tools_more.tl_db, "find_run_by_request_key", find_run_mock
        )
        monkeypatch.setattr(
            agent_tools_more.conv_db,
            "get_thread_by_id",
            create_autospec(
                agent_tools_more.conv_db.get_thread_by_id,
                spec_set=True,
                return_value={
                    "conversation_thread_id": existing_tid,
                    "workspace_id": ws_id,
                    "user_id": "ext-user-1",
                },
            ),
        )
        monkeypatch.setattr(agent_tools_more.conv_db, "create_thread", create_thread_mock)

        tokens = _bind_principal(user_id="ext-user-1", scopes=("agent:run",))
        try:
            res = await mcp_env["server"].call_tool(
                "run_company_model",
                {
                    "workspace_id": ws_id,
                    "ticker": " pdd ",
                    "mode": "audit",
                    "thesis_notes": "  Check   Margin  Bridge ",
                },
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is False
        body = _decode_result(res)
        assert body["task_id"] == existing_tid
        assert body["run_id"] == existing_rid
        assert body["deduplicated"] is True
        create_thread_mock.assert_not_called()
        assert "/dalton-check-model PDD" in agent_tools_more.build_company_model_prompt(
            ticker="PDD", mode="audit"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "mutated_field",
        [
            "workspace_id",
            "ticker",
            "mode",
            "thesis_notes",
            "thesis_notes_case",
            "thesis_notes_whitespace",
        ],
    )
    async def test_explicit_idempotency_key_rejects_mismatched_params_on_redis_and_db_hits(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        mutated_field: str,
    ) -> None:
        ws_id_1 = str(uuid4())
        ws_id_2 = str(uuid4())
        run_id = str(uuid4())
        created_threads: dict[str, dict[str, Any]] = {}
        runs_by_id: dict[str, dict[str, Any]] = {}

        async def _fake_ws_access(
            workspace_id: str,
            user_id: str,
            *,
            channel: str = "web",
            need: str = "read",
            workspace: Any = None,
        ) -> dict[str, Any]:
            return {
                "workspace_id": workspace_id,
                "user_id": user_id,
                "name": "WS",
                "is_home": False,
            }

        ws_guard = create_autospec(
            agent_tools_more.require_workspace_access,
            spec_set=True,
            side_effect=_fake_ws_access,
        )
        find_run_mock = create_autospec(
            agent_tools_more.tl_db.find_run_by_request_key,
            spec_set=True,
            return_value=None,
        )

        async def _fake_get_run(rid: str) -> dict[str, Any] | None:
            return runs_by_id.get(rid)

        get_run_mock = create_autospec(
            agent_tools_more.tl_db.get_run,
            spec_set=True,
            side_effect=_fake_get_run,
        )
        grant_mock = create_autospec(
            agent_tools_more._db_get_grant,
            spec_set=True,
            return_value={"client_name": "Remote Client"},
        )

        async def _fake_create_thread(**kwargs: Any) -> dict[str, Any]:
            created_threads[kwargs["conversation_thread_id"]] = {
                "conversation_thread_id": kwargs["conversation_thread_id"],
                "workspace_id": kwargs["workspace_id"],
                "metadata": dict(kwargs.get("metadata") or {}),
            }
            return {"conversation_thread_id": kwargs["conversation_thread_id"]}

        create_thread_mock = create_autospec(
            agent_tools_more.conv_db.create_thread,
            spec_set=True,
            side_effect=_fake_create_thread,
        )

        async def _fake_get_thread_by_id(thread_id: str) -> dict[str, Any] | None:
            return created_threads.get(thread_id)

        get_thread_mock = create_autospec(
            agent_tools_more.conv_db.get_thread_by_id,
            spec_set=True,
            side_effect=_fake_get_thread_by_id,
        )

        async def _fake_dispatch(
            *,
            thread_id: str,
            workspace_id: str,
            user_id: str,
            prompt: str,
            request_key: str,
        ) -> tuple[int, dict[str, Any]]:
            runs_by_id[run_id] = {
                "conversation_thread_id": thread_id,
                "conversation_response_id": run_id,
                "user_id": user_id,
            }
            return 202, {"thread_id": thread_id, "run_id": run_id}

        dispatch_mock = create_autospec(
            agent_tools_more._dispatch_thread_message_asgi,
            spec_set=True,
            side_effect=_fake_dispatch,
        )

        monkeypatch.setattr(agent_tools_more, "require_workspace_access", ws_guard)
        monkeypatch.setattr(
            agent_tools_more.tl_db, "find_run_by_request_key", find_run_mock
        )
        monkeypatch.setattr(agent_tools_more.tl_db, "get_run", get_run_mock)
        monkeypatch.setattr(agent_tools_more, "_db_get_grant", grant_mock)
        monkeypatch.setattr(
            agent_tools_more.conv_db, "create_thread", create_thread_mock
        )
        monkeypatch.setattr(
            agent_tools_more.conv_db, "get_thread_by_id", get_thread_mock
        )
        monkeypatch.setattr(
            agent_tools_more, "_dispatch_thread_message_asgi", dispatch_mock
        )

        base_args = {
            "workspace_id": ws_id_1,
            "ticker": "NVDA",
            "mode": "update",
            "thesis_notes": "Blackwell ramp thesis",
            "idempotency_key": f"idem-{mutated_field}",
        }
        mutated_args = dict(base_args)
        if mutated_field == "workspace_id":
            mutated_args["workspace_id"] = ws_id_2
        elif mutated_field == "ticker":
            mutated_args["ticker"] = "AMD"
        elif mutated_field == "mode":
            mutated_args["mode"] = "audit"
        elif mutated_field == "thesis_notes":
            mutated_args["thesis_notes"] = "Different bear case assumptions"
        elif mutated_field == "thesis_notes_case":
            mutated_args["thesis_notes"] = "Blackwell Ramp thesis"
        elif mutated_field == "thesis_notes_whitespace":
            mutated_args["thesis_notes"] = "Blackwell  ramp\nthesis"

        tokens = _bind_principal(user_id="ext-user-1", scopes=("agent:run",))
        try:
            first = await mcp_env["server"].call_tool("run_company_model", base_args)
            first_body = _decode_result(first)
            assert first.is_error is False
            assert "_idem_binding" not in first_body

            # 1) Redis hit with mismatched param must fail with conflict.
            redis_conflict = await mcp_env["server"].call_tool(
                "run_company_model", mutated_args
            )
            assert redis_conflict.is_error is True
            redis_conflict_body = _decode_result(redis_conflict)
            assert redis_conflict_body["error"] == "conflict"
            assert redis_conflict_body["retryable"] is False

            # 2) Clear Redis so Layer 2 DB lookup runs; mismatched param must also fail with conflict.
            mcp_env["redis"].store.clear()
            find_run_mock.return_value = {
                "conversation_thread_id": first_body["task_id"],
                "conversation_response_id": run_id,
                "user_id": "ext-user-1",
            }
            db_conflict = await mcp_env["server"].call_tool(
                "run_company_model", mutated_args
            )
            assert db_conflict.is_error is True
            db_conflict_body = _decode_result(db_conflict)
            assert db_conflict_body["error"] == "conflict"
            assert db_conflict_body["retryable"] is False

            # 3) Exact same params on DB hit succeed and deduplicate cleanly.
            db_match = await mcp_env["server"].call_tool(
                "run_company_model", base_args
            )
            assert db_match.is_error is False
            db_match_body = _decode_result(db_match)
            assert db_match_body["deduplicated"] is True
            assert db_match_body["task_id"] == first_body["task_id"]
            assert db_match_body["run_id"] == run_id
            assert "_idem_binding" not in db_match_body
        finally:
            _unbind_principal(tokens)

        assert create_thread_mock.await_count == 1
        assert dispatch_mock.await_count == 1

    @pytest.mark.asyncio
    async def test_concurrent_same_key_different_params_http200_adopted_run_conflicts_without_overwriting_redis(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ws_id = str(uuid4())
        run_id_a = str(uuid4())
        idem_key = "concurrent-key-diff-params"
        created_threads: dict[str, dict[str, Any]] = {}
        runs_by_key: dict[str, dict[str, Any]] = {}
        runs_by_id: dict[str, dict[str, Any]] = {}

        ws_guard = create_autospec(
            agent_tools_more.require_workspace_access,
            spec_set=True,
            return_value={
                "workspace_id": ws_id,
                "user_id": "ext-user-1",
                "name": "WS",
                "is_home": False,
            },
        )
        grant_mock = create_autospec(
            agent_tools_more._db_get_grant,
            spec_set=True,
            return_value={"client_name": "Remote Client"},
        )

        async def _fake_create_thread(**kwargs: Any) -> dict[str, Any]:
            created_threads[kwargs["conversation_thread_id"]] = {
                "conversation_thread_id": kwargs["conversation_thread_id"],
                "workspace_id": kwargs["workspace_id"],
                "metadata": dict(kwargs.get("metadata") or {}),
            }
            return {"conversation_thread_id": kwargs["conversation_thread_id"]}

        create_thread_mock = create_autospec(
            agent_tools_more.conv_db.create_thread,
            spec_set=True,
            side_effect=_fake_create_thread,
        )

        async def _fake_get_thread_by_id(thread_id: str) -> dict[str, Any] | None:
            return created_threads.get(thread_id)

        get_thread_mock = create_autospec(
            agent_tools_more.conv_db.get_thread_by_id,
            spec_set=True,
            side_effect=_fake_get_thread_by_id,
        )
        # Both concurrent callers miss Layer-2 pre-check before START commits.
        find_run_mock = create_autospec(
            agent_tools_more.tl_db.find_run_by_request_key,
            spec_set=True,
            return_value=None,
        )

        async def _fake_get_run(rid: str) -> dict[str, Any] | None:
            return runs_by_id.get(rid)

        get_run_mock = create_autospec(
            agent_tools_more.tl_db.get_run,
            spec_set=True,
            side_effect=_fake_get_run,
        )

        # Simulate messaging.py:1507 — first dispatch commits run_id_a on thread_a;
        # second concurrent dispatch hits DuplicateRequestError and returns HTTP 200
        # with caller's newly created thread_b + adopted run_id_a.
        async def _fake_dispatch(
            *,
            thread_id: str,
            workspace_id: str,
            user_id: str,
            prompt: str,
            request_key: str,
        ) -> tuple[int, dict[str, Any]]:
            existing = runs_by_key.get(request_key)
            if existing is not None:
                return 200, {
                    "status": "dispatched",
                    "thread_id": thread_id,
                    "run_id": existing["conversation_response_id"],
                    "workspace_id": workspace_id,
                }
            row = {
                "conversation_thread_id": thread_id,
                "conversation_response_id": run_id_a,
                "user_id": user_id,
                "request_key": request_key,
            }
            runs_by_key[request_key] = row
            runs_by_id[run_id_a] = row
            return 200, {
                "status": "dispatched",
                "thread_id": thread_id,
                "run_id": run_id_a,
                "workspace_id": workspace_id,
            }

        dispatch_mock = create_autospec(
            agent_tools_more._dispatch_thread_message_asgi,
            spec_set=True,
            side_effect=_fake_dispatch,
        )

        monkeypatch.setattr(agent_tools_more, "require_workspace_access", ws_guard)
        monkeypatch.setattr(agent_tools_more, "_db_get_grant", grant_mock)
        monkeypatch.setattr(
            agent_tools_more.conv_db, "create_thread", create_thread_mock
        )
        monkeypatch.setattr(
            agent_tools_more.conv_db, "get_thread_by_id", get_thread_mock
        )
        monkeypatch.setattr(
            agent_tools_more.tl_db, "find_run_by_request_key", find_run_mock
        )
        monkeypatch.setattr(agent_tools_more.tl_db, "get_run", get_run_mock)
        monkeypatch.setattr(
            agent_tools_more, "_dispatch_thread_message_asgi", dispatch_mock
        )

        tokens = _bind_principal(user_id="ext-user-1", scopes=("agent:run",))
        try:
            # Request A commits first and populates Redis.
            res_a = await mcp_env["server"].call_tool(
                "run_company_model",
                {
                    "workspace_id": ws_id,
                    "ticker": "NVDA",
                    "mode": "update",
                    "thesis_notes": "NVDA thesis",
                    "idempotency_key": idem_key,
                },
            )
            assert res_a.is_error is False
            body_a = _decode_result(res_a)
            rk = agent_tools_more.compute_request_key_uuid5(
                user_id="ext-user-1",
                tool_name="run_company_model",
                idempotency_key=idem_key,
                implicit_parts=(),
            )
            redis_key = f"dalton:mcp:idem:{rk}"
            redis_before = mcp_env["redis"].store[redis_key]

            # Simulate concurrent Request B that missed Redis lock wait ("unavailable")
            # and reached dispatch with different params (ticker=AMD).
            acquire_miss = create_autospec(
                agent_tools_more._idem_acquire,
                spec_set=True,
                return_value=("unavailable", None, None),
            )
            monkeypatch.setattr(agent_tools_more, "_idem_acquire", acquire_miss)

            res_b = await mcp_env["server"].call_tool(
                "run_company_model",
                {
                    "workspace_id": ws_id,
                    "ticker": "AMD",
                    "mode": "update",
                    "thesis_notes": "NVDA thesis",
                    "idempotency_key": idem_key,
                },
            )
        finally:
            _unbind_principal(tokens)

        assert res_b.is_error is True
        body_b = _decode_result(res_b)
        assert body_b["error"] == "conflict"
        assert body_b["retryable"] is False
        # Request A's Redis entry must stay intact (never overwritten by Request B).
        assert mcp_env["redis"].store[redis_key] == redis_before
        stored_a = json.loads(mcp_env["redis"].store[redis_key])
        assert stored_a["task_id"] == body_a["task_id"]
        assert stored_a["ticker"] == "NVDA"

    @pytest.mark.asyncio
    async def test_concurrent_same_key_same_params_http200_adopted_run_returns_original_thread(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ws_id = str(uuid4())
        run_id_a = str(uuid4())
        idem_key = "concurrent-key-same-params"
        created_threads: dict[str, dict[str, Any]] = {}
        runs_by_key: dict[str, dict[str, Any]] = {}
        runs_by_id: dict[str, dict[str, Any]] = {}

        ws_guard = create_autospec(
            agent_tools_more.require_workspace_access,
            spec_set=True,
            return_value={
                "workspace_id": ws_id,
                "user_id": "ext-user-1",
                "name": "WS",
                "is_home": False,
            },
        )
        grant_mock = create_autospec(
            agent_tools_more._db_get_grant,
            spec_set=True,
            return_value={"client_name": "Remote Client"},
        )

        async def _fake_create_thread(**kwargs: Any) -> dict[str, Any]:
            created_threads[kwargs["conversation_thread_id"]] = {
                "conversation_thread_id": kwargs["conversation_thread_id"],
                "workspace_id": kwargs["workspace_id"],
                "metadata": dict(kwargs.get("metadata") or {}),
            }
            return {"conversation_thread_id": kwargs["conversation_thread_id"]}

        create_thread_mock = create_autospec(
            agent_tools_more.conv_db.create_thread,
            spec_set=True,
            side_effect=_fake_create_thread,
        )

        async def _fake_get_thread_by_id(thread_id: str) -> dict[str, Any] | None:
            return created_threads.get(thread_id)

        get_thread_mock = create_autospec(
            agent_tools_more.conv_db.get_thread_by_id,
            spec_set=True,
            side_effect=_fake_get_thread_by_id,
        )
        find_run_mock = create_autospec(
            agent_tools_more.tl_db.find_run_by_request_key,
            spec_set=True,
            return_value=None,
        )

        async def _fake_get_run(rid: str) -> dict[str, Any] | None:
            return runs_by_id.get(rid)

        get_run_mock = create_autospec(
            agent_tools_more.tl_db.get_run,
            spec_set=True,
            side_effect=_fake_get_run,
        )

        async def _fake_dispatch(
            *,
            thread_id: str,
            workspace_id: str,
            user_id: str,
            prompt: str,
            request_key: str,
        ) -> tuple[int, dict[str, Any]]:
            existing = runs_by_key.get(request_key)
            if existing is not None:
                return 200, {
                    "status": "dispatched",
                    "thread_id": thread_id,
                    "run_id": existing["conversation_response_id"],
                    "workspace_id": workspace_id,
                }
            row = {
                "conversation_thread_id": thread_id,
                "conversation_response_id": run_id_a,
                "user_id": user_id,
                "request_key": request_key,
            }
            runs_by_key[request_key] = row
            runs_by_id[run_id_a] = row
            return 200, {
                "status": "dispatched",
                "thread_id": thread_id,
                "run_id": run_id_a,
                "workspace_id": workspace_id,
            }

        dispatch_mock = create_autospec(
            agent_tools_more._dispatch_thread_message_asgi,
            spec_set=True,
            side_effect=_fake_dispatch,
        )

        monkeypatch.setattr(agent_tools_more, "require_workspace_access", ws_guard)
        monkeypatch.setattr(agent_tools_more, "_db_get_grant", grant_mock)
        monkeypatch.setattr(
            agent_tools_more.conv_db, "create_thread", create_thread_mock
        )
        monkeypatch.setattr(
            agent_tools_more.conv_db, "get_thread_by_id", get_thread_mock
        )
        monkeypatch.setattr(
            agent_tools_more.tl_db, "find_run_by_request_key", find_run_mock
        )
        monkeypatch.setattr(agent_tools_more.tl_db, "get_run", get_run_mock)
        monkeypatch.setattr(
            agent_tools_more, "_dispatch_thread_message_asgi", dispatch_mock
        )

        same_args = {
            "workspace_id": ws_id,
            "ticker": "NVDA",
            "mode": "update",
            "thesis_notes": "NVDA thesis",
            "idempotency_key": idem_key,
        }

        tokens = _bind_principal(user_id="ext-user-1", scopes=("agent:run",))
        try:
            res_a = await mcp_env["server"].call_tool("run_company_model", same_args)
            assert res_a.is_error is False
            body_a = _decode_result(res_a)

            acquire_miss = create_autospec(
                agent_tools_more._idem_acquire,
                spec_set=True,
                return_value=("unavailable", None, None),
            )
            monkeypatch.setattr(agent_tools_more, "_idem_acquire", acquire_miss)

            res_b = await mcp_env["server"].call_tool("run_company_model", same_args)
        finally:
            _unbind_principal(tokens)

        assert res_b.is_error is False
        body_b = _decode_result(res_b)
        assert body_b["deduplicated"] is True
        assert body_b["task_id"] == body_a["task_id"]
        assert body_b["run_id"] == run_id_a
        assert body_b["dalton_url"] == f"https://dalton.example.com/chat/{body_a['task_id']}"


# ---------------------------------------------------------------------------
# 5. get_earnings_calendar (strict personal scope isolation & data reuse)
# ---------------------------------------------------------------------------


class TestGetEarningsCalendar:
    @pytest.mark.asyncio
    async def test_watchlist_scope_returns_only_callers_symbols_and_merges_estimates(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        upcoming_1 = (date.today() + timedelta(days=5)).isoformat()
        upcoming_2 = (date.today() + timedelta(days=10)).isoformat()

        cov_summary_mock = create_autospec(
            agent_tools_more.coverage_service.list_user_coverage_summary,
            spec_set=True,
            return_value={
                "core": [{"ticker": "NVDA"}],
                "watch": [{"ticker": "AAPL"}],
                "radar": [],
            },
        )
        wl_lists_mock = create_autospec(
            agent_tools_more.watchlist_db.get_user_watchlists,
            spec_set=True,
            return_value=[],
        )
        mirror_mock = create_autospec(
            agent_tools_more.coverage_service.query_user_earnings_calendar,
            spec_set=True,
            return_value={
                "data": [
                    {
                        "symbol": "NVDA",
                        "date": upcoming_1,
                        "timing": "AMC",
                        "quarter": "Q3 FY27",
                    },
                    {
                        # Extra symbol not in caller's active watchlist must be filtered out.
                        "symbol": "TSLA",
                        "date": upcoming_1,
                        "timing": "BMO",
                        "quarter": "Q4 FY26",
                    },
                ],
                "count": 2,
                "mirror_empty": False,
            },
        )
        market_cal_mock = create_autospec(
            agent_tools_more.calendar_app.get_earnings_calendar,
            spec_set=True,
            return_value=EarningsCalendarResponse(
                data=[
                    EarningsEvent(
                        symbol="NVDA",
                        date=upcoming_1,
                        epsEstimated=1.15,
                        revenueEstimated=38_500_000_000.0,
                    ),
                    EarningsEvent(
                        symbol="AAPL",
                        date=upcoming_2,
                        epsEstimated=2.35,
                        revenueEstimated=124_000_000_000.0,
                    ),
                    # Unrelated market-wide ticker owned by another user must never leak.
                    EarningsEvent(
                        symbol="MSFT",
                        date=upcoming_1,
                        epsEstimated=3.10,
                        revenueEstimated=68_000_000_000.0,
                    ),
                ],
                count=3,
            ),
        )

        monkeypatch.setattr(
            agent_tools_more.coverage_service,
            "list_user_coverage_summary",
            cov_summary_mock,
        )
        monkeypatch.setattr(
            agent_tools_more.watchlist_db, "get_user_watchlists", wl_lists_mock
        )
        monkeypatch.setattr(
            agent_tools_more.coverage_service,
            "query_user_earnings_calendar",
            mirror_mock,
        )
        monkeypatch.setattr(
            agent_tools_more.calendar_app, "get_earnings_calendar", market_cal_mock
        )

        tokens = _bind_principal(user_id="ext-user-1", scopes=("agent:read",))
        try:
            res = await mcp_env["server"].call_tool(
                "get_earnings_calendar",
                {"scope": "watchlist", "days_ahead": 30},
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is False
        body = _decode_result(res)
        symbols = [ev["symbol"] for ev in body["events"]]
        assert symbols == ["NVDA", "AAPL"]
        assert "MSFT" not in symbols
        assert "TSLA" not in symbols

        nvda = body["events"][0]
        assert nvda["report_date"] == upcoming_1
        assert nvda["time_of_day"] == "AMC"
        assert nvda["fiscal_period"] == "Q3 FY27"
        assert nvda["eps_estimate"] == 1.15
        assert nvda["revenue_estimate"] == 38_500_000_000.0

        cov_summary_mock.assert_awaited_once_with("ext-user-1")
        mirror_mock.assert_awaited_once()
        assert mirror_mock.await_args.args[0] == "ext-user-1"

    @pytest.mark.asyncio
    async def test_portfolio_scope_isolates_to_callers_holdings_only(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        upcoming = (date.today() + timedelta(days=7)).isoformat()

        portfolio_mock = create_autospec(
            agent_tools_more.portfolio_db.get_user_portfolio,
            spec_set=True,
            return_value=[{"symbol": "META"}],
        )
        mirror_mock = create_autospec(
            agent_tools_more.coverage_service.query_user_earnings_calendar,
            spec_set=True,
            return_value={
                "data": [
                    {"symbol": "META", "date": upcoming, "timing": "AMC", "quarter": "Q4"},
                    {"symbol": "NVDA", "date": upcoming, "timing": "AMC", "quarter": "Q4"},
                ],
                "count": 2,
                "mirror_empty": False,
            },
        )
        market_cal_mock = create_autospec(
            agent_tools_more.calendar_app.get_earnings_calendar,
            spec_set=True,
            return_value=EarningsCalendarResponse(
                data=[
                    EarningsEvent(symbol="META", date=upcoming, epsEstimated=6.2),
                    EarningsEvent(symbol="AMZN", date=upcoming, epsEstimated=1.5),
                ],
                count=2,
            ),
        )
        monkeypatch.setattr(
            agent_tools_more.portfolio_db, "get_user_portfolio", portfolio_mock
        )
        monkeypatch.setattr(
            agent_tools_more.coverage_service,
            "query_user_earnings_calendar",
            mirror_mock,
        )
        monkeypatch.setattr(
            agent_tools_more.calendar_app, "get_earnings_calendar", market_cal_mock
        )

        tokens = _bind_principal(user_id="ext-user-2", scopes=("agent:read",))
        try:
            res = await mcp_env["server"].call_tool(
                "get_earnings_calendar",
                {"scope": "portfolio", "days_ahead": 14},
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is False
        body = _decode_result(res)
        assert [ev["symbol"] for ev in body["events"]] == ["META"]
        portfolio_mock.assert_awaited_once_with("ext-user-2")

    @pytest.mark.asyncio
    async def test_tickers_scope_requires_non_empty_list_and_filters_strictly(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        upcoming = (date.today() + timedelta(days=3)).isoformat()

        tokens = _bind_principal(user_id="ext-user-1", scopes=("agent:read",))
        try:
            empty_res = await mcp_env["server"].call_tool(
                "get_earnings_calendar",
                {"scope": "tickers", "tickers": []},
            )
        finally:
            _unbind_principal(tokens)
        assert empty_res.is_error is True
        assert _decode_result(empty_res)["error"] == "invalid_argument"

        mirror_mock = create_autospec(
            agent_tools_more.coverage_service.query_user_earnings_calendar,
            spec_set=True,
            return_value={"data": [], "count": 0, "mirror_empty": True},
        )
        market_cal_mock = create_autospec(
            agent_tools_more.calendar_app.get_earnings_calendar,
            spec_set=True,
            return_value=EarningsCalendarResponse(
                data=[
                    EarningsEvent(symbol="AMD", date=upcoming, epsEstimated=0.95),
                    EarningsEvent(symbol="INTC", date=upcoming, epsEstimated=0.12),
                ],
                count=2,
            ),
        )
        monkeypatch.setattr(
            agent_tools_more.coverage_service,
            "query_user_earnings_calendar",
            mirror_mock,
        )
        monkeypatch.setattr(
            agent_tools_more.calendar_app, "get_earnings_calendar", market_cal_mock
        )

        tokens = _bind_principal(user_id="ext-user-1", scopes=("agent:read",))
        try:
            res = await mcp_env["server"].call_tool(
                "get_earnings_calendar",
                {"scope": "tickers", "tickers": ["amd"]},
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is False
        body = _decode_result(res)
        assert [ev["symbol"] for ev in body["events"]] == ["AMD"]
        assert body["events"][0]["eps_estimate"] == 0.95


# ---------------------------------------------------------------------------
# 6. Unified /mcp gateway entry enforces account suspension (admit_caller)
# ---------------------------------------------------------------------------


class TestSuspendedAccountGatewayGate:
    @pytest.mark.asyncio
    async def test_suspended_account_is_refused_at_mcp_gateway_entry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DALTON_PUBLIC_URL", "https://dalton.example.com")
        has_cap_mock = create_autospec(
            mcp_server_mod.has_capability, spec_set=True, return_value=True
        )
        verify_mock = create_autospec(
            mcp_server_mod.verify_mcp_access_token,
            spec_set=True,
            return_value=OAuthPrincipal(
                user_id="suspended-user-1",
                client_id="https://client.example/mcp.json",
                sid=str(uuid4()),
                audience="https://dalton.example.com/mcp",
                scopes=("agent:read", "workspace:write", "agent:run"),
            ),
        )
        teams_open_mock = create_autospec(
            membership_service.teams_door_open, spec_set=True, return_value=True
        )
        admit_mock = create_autospec(
            account_service.admit,
            spec_set=True,
            side_effect=account_service.AccountSuspended(
                status_code=403,
                detail={
                    "message": "This account's access to Acme has ended.",
                    "type": account_service.ACCOUNT_SUSPENDED,
                    "organization": "Acme",
                },
            ),
        )
        create_web_mock = create_autospec(
            agent_tools_more.create_workspace_for_web, spec_set=True
        )
        monkeypatch.setattr(mcp_server_mod, "has_capability", has_cap_mock)
        monkeypatch.setattr(mcp_server_mod, "verify_mcp_access_token", verify_mock)
        monkeypatch.setattr(membership_service, "teams_door_open", teams_open_mock)
        monkeypatch.setattr(account_service, "admit", admit_mock)
        monkeypatch.setattr(
            agent_tools_more, "create_workspace_for_web", create_web_mock
        )

        app = FastAPI()
        mcp_server_mod.mount_mcp_gateway(app, server=mcp_server_mod.create_mcp_server())

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://dalton.example.com"
        ) as client:
            resp = await client.post(
                "/mcp",
                headers={
                    "Authorization": "Bearer suspended-token",
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "create_workspace",
                        "arguments": {"name": "NVDA"},
                    },
                },
            )

        assert resp.status_code == 403
        assert resp.headers.get("cache-control") == "no-store"
        body = resp.json()
        assert body["error"] == account_service.ACCOUNT_SUSPENDED
        admit_mock.assert_awaited_once_with("suspended-user-1")
        create_web_mock.assert_not_called()


class TestLane266AgentMoreHardening:
    """Targeted regression test for expired run_company_model receipt read failure."""

    @pytest.mark.asyncio
    async def test_expired_model_receipt_read_failure_returns_retryable_without_writing_redis(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ws_id = str(uuid4())
        existing_tid = str(uuid4())
        existing_rid = str(uuid4())

        monkeypatch.setattr(
            agent_tools_more,
            "require_workspace_access",
            create_autospec(
                agent_tools_more.require_workspace_access,
                spec_set=True,
                return_value={"workspace_id": ws_id, "user_id": "ext-user-1", "is_home": False},
            ),
        )
        monkeypatch.setattr(
            agent_tools_more.tl_db,
            "find_run_by_request_key",
            create_autospec(
                agent_tools_more.tl_db.find_run_by_request_key,
                spec_set=True,
                return_value={
                    "conversation_thread_id": existing_tid,
                    "conversation_response_id": existing_rid,
                    "user_id": "ext-user-1",
                },
            ),
        )
        monkeypatch.setattr(
            agent_tools_more.conv_db,
            "get_thread_by_id",
            create_autospec(
                agent_tools_more.conv_db.get_thread_by_id,
                spec_set=True,
                side_effect=RuntimeError("db down"),
            ),
        )
        create_thread_mock = create_autospec(agent_tools_more.conv_db.create_thread, spec_set=True)
        monkeypatch.setattr(agent_tools_more.conv_db, "create_thread", create_thread_mock)

        tokens = _bind_principal(user_id="ext-user-1", scopes=("agent:run",))
        try:
            res = await mcp_env["server"].call_tool(
                "run_company_model",
                {"workspace_id": ws_id, "ticker": "NVDA", "mode": "audit"},
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is True
        body = _decode_result(res)
        assert body["error"] == "service_unavailable"
        assert body["retryable"] is True
        assert not any(k.startswith("dalton:mcp:idem:") for k in mcp_env["redis"].store)
        create_thread_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_explicit_idem_missing_thread_row_returns_retryable_not_conflict_and_home_id_rejected(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.server.database.home_workspace import get_home_workspace_id

        uid = "ext-user-1"
        ws_id = str(uuid4())
        existing_tid = str(uuid4())
        existing_rid = str(uuid4())

        # 1) Explicit idempotency key hits existing run in DB, but thread row cannot be read -> retryable, NOT conflict.
        ws_access_mock = create_autospec(
            agent_tools_more.require_workspace_access,
            spec_set=True,
            return_value={"workspace_id": ws_id, "user_id": uid, "is_home": False},
        )
        monkeypatch.setattr(agent_tools_more, "require_workspace_access", ws_access_mock)
        monkeypatch.setattr(
            agent_tools_more.tl_db,
            "find_run_by_request_key",
            create_autospec(
                agent_tools_more.tl_db.find_run_by_request_key,
                spec_set=True,
                return_value={
                    "conversation_thread_id": existing_tid,
                    "conversation_response_id": existing_rid,
                    "user_id": uid,
                },
            ),
        )
        monkeypatch.setattr(
            agent_tools_more.conv_db,
            "get_thread_by_id",
            create_autospec(
                agent_tools_more.conv_db.get_thread_by_id,
                spec_set=True,
                return_value=None,
            ),
        )
        tokens = _bind_principal(user_id=uid, scopes=("agent:run",))
        try:
            missing_res = await mcp_env["server"].call_tool(
                "run_company_model",
                {
                    "workspace_id": ws_id,
                    "ticker": "NVDA",
                    "mode": "audit",
                    "idempotency_key": "explicit-missing-thread",
                },
            )
        finally:
            _unbind_principal(tokens)

        assert missing_res.is_error is True
        missing_body = _decode_result(missing_res)
        assert missing_body["error"] == "service_unavailable"
        assert missing_body["retryable"] is True
        assert not any(k.startswith("dalton:mcp:idem:") for k in mcp_env["redis"].store)

        # 2) Home workspace ID is rejected via is_home_id(uid, ws_arg) even without row flags.
        user_home_id = get_home_workspace_id(uid)
        ws_access_mock.return_value = {"workspace_id": user_home_id, "user_id": uid}
        tokens = _bind_principal(user_id=uid, scopes=("agent:run",))
        try:
            home_res = await mcp_env["server"].call_tool(
                "run_company_model",
                {"workspace_id": user_home_id, "ticker": "NVDA", "mode": "audit"},
            )
        finally:
            _unbind_principal(tokens)

        assert home_res.is_error is True
        assert _decode_result(home_res)["error"] == "invalid_argument"

    @pytest.mark.asyncio
    async def test_explicit_idem_receipt_uses_migrated_thread_workspace_over_binding(
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Receipt workspace_id comes from the thread row (even after workspace merge), not old binding."""
        uid = "ext-user-1"
        ws_old = str(uuid4())
        ws_merged = str(uuid4())
        existing_tid = str(uuid4())
        existing_rid = str(uuid4())

        binding = agent_tools_more._build_model_idem_binding(
            workspace_id=ws_old,
            ticker="NVDA",
            mode="audit",
            thesis_notes="",
        )
        monkeypatch.setattr(
            agent_tools_more,
            "require_workspace_access",
            create_autospec(
                agent_tools_more.require_workspace_access,
                spec_set=True,
                return_value={"workspace_id": ws_old, "user_id": uid, "is_home": False},
            ),
        )
        monkeypatch.setattr(
            agent_tools_more.tl_db,
            "find_run_by_request_key",
            create_autospec(
                agent_tools_more.tl_db.find_run_by_request_key,
                spec_set=True,
                return_value={
                    "conversation_thread_id": existing_tid,
                    "conversation_response_id": existing_rid,
                    "user_id": uid,
                },
            ),
        )
        monkeypatch.setattr(
            agent_tools_more.conv_db,
            "get_thread_by_id",
            create_autospec(
                agent_tools_more.conv_db.get_thread_by_id,
                spec_set=True,
                return_value={
                    "conversation_thread_id": existing_tid,
                    "workspace_id": ws_merged,
                    "user_id": uid,
                    "metadata": {
                        agent_tools_more._THREAD_IDEM_BINDING_META_KEY: binding,
                    },
                },
            ),
        )

        tokens = _bind_principal(user_id=uid, scopes=("agent:run",))
        try:
            res = await mcp_env["server"].call_tool(
                "run_company_model",
                {
                    "workspace_id": ws_old,
                    "ticker": "NVDA",
                    "mode": "audit",
                    "idempotency_key": "merged-ws-key",
                },
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is False
        body = _decode_result(res)
        assert body["deduplicated"] is True
        assert body["task_id"] == existing_tid
        assert body["workspace_id"] == ws_merged
        cached_entries = [
            json.loads(v)
            for k, v in mcp_env["redis"].store.items()
            if k.startswith("dalton:mcp:idem:")
        ]
        assert len(cached_entries) == 1
        assert cached_entries[0]["workspace_id"] == ws_merged
