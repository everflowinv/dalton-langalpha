"""Unit tests for MCP gateway Step 2: guards, migration d071, and 13 agent tools."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, create_autospec
from uuid import uuid4

import pytest
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from fastapi import HTTPException
from mcp.types import CallToolResult

from src.dalton.mcp_gateway import agent_tools, guards, server as mcp_server_mod
from src.dalton.monitors.models import MonitorRecord
from src.server.dependencies.principal import Principal
from src.server.services.thread_output import ThreadOutput

REPO_ROOT = Path(__file__).resolve().parents[3]

EXPECTED_STEP2_TOOLS: frozenset[str] = frozenset(
    {
        "list_workspaces",
        "list_workspace_files",
        "read_workspace_file",
        "submit_research_task",
        "get_task_status",
        "get_task_result",
        "list_reports_and_cards",
        "read_report_or_card",
        "list_automations",
        "run_automation",
        "get_automation_runs",
        "get_watchlist",
        "get_portfolio",
    }
)
EXCLUDED_NEXT_STEP_TOOLS: frozenset[str] = frozenset(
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


def _bind_principal(
    *,
    user_id: str = "ext-user-1",
    scopes: tuple[str, ...] = ("agent:read", "agent:run", "data:read"),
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


def _make_monitor(
    *,
    monitor_id: str,
    slug: str,
    owner_user_id: str,
    visibility: str,
    title: str = "Monitor",
    member_user_ids: tuple[str, ...] = (),
) -> MonitorRecord:
    now = datetime.now(timezone.utc)
    return MonitorRecord(
        monitor_id=monitor_id,
        slug=slug,
        artifact_id=str(uuid4()),
        owner_user_id=owner_user_id,
        title=title,
        category="overview",
        sort_order=0,
        visibility=visibility,  # type: ignore[arg-type]
        published_seq=1,
        keep_updated=False,
        source_kind="workspace",
        source_ref=None,
        acl_revision=1,
        created_at=now,
        updated_at=now,
        artifact_code=f"code-{slug}",
        workspace_id=str(uuid4()),
        entry_path="monitor.md",
        owner_name="Owner",
        owner_email="owner@example.com",
        member_user_ids=member_user_ids,
    )


@pytest.fixture
def mcp_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Wire fake Redis, external tier default, public URL, and autospec audit writer."""
    fake_redis = _FakeRedisClient()
    cache = _FakeCacheWrapper(fake_redis, enabled=True)

    monkeypatch.setenv("DALTON_PUBLIC_URL", "https://dalton.example.com")
    monkeypatch.setattr(guards, "get_cache_client", lambda: cache)
    monkeypatch.setattr(agent_tools, "get_cache_client", lambda: cache)

    tier_mock = create_autospec(guards.get_user_tier, spec_set=True, return_value="external")
    monkeypatch.setattr(guards, "get_user_tier", tier_mock)
    monkeypatch.setattr(agent_tools, "get_user_tier", tier_mock)

    open_runs_mock = create_autospec(
        guards.tl_db.open_runs_of_user, spec_set=True, return_value=[]
    )
    monkeypatch.setattr(guards.tl_db, "open_runs_of_user", open_runs_mock)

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
# 1. Registration, Annotations, Vendor Neutrality & Migration d071
# ---------------------------------------------------------------------------


class TestRegistrationAndMigration:
    @pytest.mark.asyncio
    async def test_registers_13_step2_tools_with_readonly_annotations_and_no_excluded(
        self, mcp_env: dict[str, Any]
    ) -> None:
        server = mcp_env["server"]
        tools = await server.list_tools()
        by_name = {t.name: t for t in tools}

        assert EXPECTED_STEP2_TOOLS.issubset(by_name.keys())
        assert EXCLUDED_NEXT_STEP_TOOLS.isdisjoint(by_name.keys())
        assert "get_account_context" in by_name

        for name in EXPECTED_STEP2_TOOLS | {"get_account_context"}:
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

    def test_d071_migration_single_head_and_audit_table(self) -> None:
        cfg = AlembicConfig()
        cfg.set_main_option("script_location", str(REPO_ROOT / "src" / "dalton" / "migrations"))
        script_dir = ScriptDirectory.from_config(cfg)
        assert script_dir.get_heads() == ["d071"]
        rev = script_dir.get_revision("d071")
        assert rev is not None
        assert rev.down_revision == "d070"

        ddl_src = (
            REPO_ROOT
            / "src"
            / "dalton"
            / "migrations"
            / "versions"
            / "d071_add_dalton_mcp_audit_logs.py"
        ).read_text(encoding="utf-8")
        for token in (
            "dalton_mcp_audit_logs",
            "idx_dalton_mcp_audit_logs_user_created",
            "idx_dalton_mcp_audit_logs_tool_created",
            "args_summary",
            "upstream_sources",
        ):
            assert token in ddl_src


# ---------------------------------------------------------------------------
# 2. External Account Isolation (workspaces, monitors, company automations)
# ---------------------------------------------------------------------------


class TestExternalAccountIsolation:
    @pytest.mark.asyncio
    async def test_external_cannot_access_colleague_workspace_files(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ws_guard = create_autospec(
            agent_tools.require_workspace_access,
            spec_set=True,
            side_effect=HTTPException(status_code=404, detail="Workspace not found"),
        )
        list_files_mock = create_autospec(
            agent_tools.workspace_files_crud.list_workspace_files,
            spec_set=True,
        )
        monkeypatch.setattr(agent_tools, "require_workspace_access", ws_guard)
        monkeypatch.setattr(
            agent_tools.workspace_files_crud, "list_workspace_files", list_files_mock
        )

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            res = await mcp_env["server"].call_tool(
                "list_workspace_files",
                {"workspace_id": str(uuid4())},
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is True
        body = _decode_result(res)
        assert body["error"] == "not_found"
        assert body["retryable"] is False
        list_files_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_external_cannot_list_or_read_internal_company_monitors(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ws_list_mock = create_autospec(
            agent_tools.ws_db.get_workspaces_for_user,
            spec_set=True,
            return_value=([], 0),
        )
        verdicts_mock = create_autospec(
            agent_tools.verdict_db.list_user_verdicts,
            spec_set=True,
            return_value=[],
        )
        # Even if list_monitors_for_user returned a company/members row, defense-in-depth drops it.
        monitors_list_mock = create_autospec(
            agent_tools.monitor_service.list_monitors_for_user,
            spec_set=True,
            return_value=[
                {
                    "monitor_id": "mon-company-1",
                    "slug": "internal-board",
                    "title": "Internal Board",
                    "owner_user_id": "internal-owner",
                    "visibility": "company",
                    "updated_at": "2026-12-03T01:00:00+00:00",
                },
                {
                    "monitor_id": "mon-members-1",
                    "slug": "members-board",
                    "title": "Members Board",
                    "owner_user_id": "internal-owner",
                    "visibility": "members",
                    "updated_at": "2026-12-03T01:00:00+00:00",
                },
                {
                    "monitor_id": "mon-public-1",
                    "slug": "public-board",
                    "title": "Public Board",
                    "owner_user_id": "admin-1",
                    "visibility": "public",
                    "updated_at": "2026-12-03T02:00:00+00:00",
                },
            ],
        )
        shared_docs_mock = create_autospec(
            agent_tools.shared_documents.list_shared_documents_for_user,
            spec_set=True,
            return_value=[
                {
                    "doc_id": "d-1",
                    "artifact_id": "art-company-1",
                    "artifact_code": "c1",
                    "title": "Company Doc",
                    "owner_user_id": "internal-owner",
                    "visibility": "company",
                    "updated_at": "2026-12-03T01:00:00+00:00",
                }
            ],
        )
        monkeypatch.setattr(agent_tools.ws_db, "get_workspaces_for_user", ws_list_mock)
        monkeypatch.setattr(agent_tools.verdict_db, "list_user_verdicts", verdicts_mock)
        monkeypatch.setattr(
            agent_tools.monitor_service, "list_monitors_for_user", monitors_list_mock
        )
        monkeypatch.setattr(
            agent_tools.shared_documents,
            "list_shared_documents_for_user",
            shared_docs_mock,
        )

        # Direct read of a company monitor must also be refused by can_view_monitor.
        company_mon = _make_monitor(
            monitor_id="mon-company-1",
            slug="internal-board",
            owner_user_id="internal-owner",
            visibility="company",
            title="Internal Board",
        )
        get_mon_mock = create_autospec(
            agent_tools.monitor_db.get_monitor_by_id,
            spec_set=True,
            return_value=company_mon,
        )
        can_view_mock = create_autospec(
            agent_tools.can_view_monitor,
            spec_set=True,
            return_value=False,
        )
        monkeypatch.setattr(agent_tools.monitor_db, "get_monitor_by_id", get_mon_mock)
        monkeypatch.setattr(agent_tools, "can_view_monitor", can_view_mock)

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            list_res = await mcp_env["server"].call_tool(
                "list_reports_and_cards", {"kind": "monitor"}
            )
            read_res = await mcp_env["server"].call_tool(
                "read_report_or_card", {"item_id": "mon:mon-company-1"}
            )
        finally:
            _unbind_principal(tokens)

        assert list_res.is_error is False
        listed = _decode_result(list_res)
        item_ids = [it["item_id"] for it in listed["items"]]
        assert item_ids == ["mon:mon-public-1"]

        assert read_res.is_error is True
        err = _decode_result(read_res)
        assert err["error"] == "not_found"
        can_view_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_external_cannot_list_or_run_company_automations(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        own_aid = str(uuid4())
        company_aid = str(uuid4())
        list_auto_mock = create_autospec(
            agent_tools.auto_db.list_automations,
            spec_set=True,
            return_value=(
                [
                    {
                        "automation_id": own_aid,
                        "user_id": "ext-user-1",
                        "name": "My Daily Note",
                        "scope": "personal",
                        "status": "active",
                        "trigger_type": "cron",
                        "cron_expression": "0 8 * * *",
                        "timezone": "UTC",
                    },
                    {
                        "automation_id": company_aid,
                        "user_id": "ext-user-1",
                        "name": "Company Brief",
                        "scope": "company",
                        "status": "active",
                    },
                    {
                        "automation_id": "data:market_sync",
                        "user_id": "ext-user-1",
                        "name": "Data Sync",
                        "scope": "company",
                        "status": "active",
                    },
                ],
                3,
            ),
        )
        get_auto_mock = create_autospec(
            agent_tools.auto_db.get_automation,
            spec_set=True,
            return_value={
                "automation_id": company_aid,
                "user_id": "system:dalton-company",
                "scope": "company",
                "name": "Company Brief",
            },
        )
        trigger_mock = create_autospec(
            agent_tools.automation_lifecycle.trigger_automation,
            spec_set=True,
        )
        monkeypatch.setattr(agent_tools.auto_db, "list_automations", list_auto_mock)
        monkeypatch.setattr(agent_tools.auto_db, "get_automation", get_auto_mock)
        monkeypatch.setattr(
            agent_tools.automation_lifecycle, "trigger_automation", trigger_mock
        )

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            list_res = await mcp_env["server"].call_tool("list_automations", {})
            run_company_res = await mcp_env["server"].call_tool(
                "run_automation", {"automation_id": company_aid}
            )
            run_data_res = await mcp_env["server"].call_tool(
                "run_automation", {"automation_id": "data:market_sync"}
            )
        finally:
            _unbind_principal(tokens)

        assert list_res.is_error is False
        items = _decode_result(list_res)["items"]
        assert [it["automation_id"] for it in items] == [own_aid]

        assert run_company_res.is_error is True
        assert _decode_result(run_company_res)["error"] == "not_found"
        assert run_data_res.is_error is True
        assert _decode_result(run_data_res)["error"] == "not_found"
        trigger_mock.assert_not_called()


# ---------------------------------------------------------------------------
# 3. Async Task Submission & Two-Layer Idempotency
# ---------------------------------------------------------------------------


class TestSubmitResearchTaskAndIdempotency:
    @pytest.mark.asyncio
    async def test_submit_deduplicates_via_redis_and_db_and_stamps_client_prefix(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        home_ws_id = str(uuid4())
        grant_id = str(uuid4())
        created_threads: list[dict[str, Any]] = []
        dispatched_calls: list[dict[str, Any]] = []
        stored_runs_by_key: dict[str, dict[str, Any]] = {}

        home_mock = create_autospec(
            agent_tools.ws_db.get_or_create_home_workspace,
            spec_set=True,
            return_value={"workspace_id": home_ws_id, "user_id": "ext-user-1"},
        )
        grant_mock = create_autospec(
            agent_tools._db_get_grant,
            spec_set=True,
            return_value={
                "id": grant_id,
                "user_id": "ext-user-1",
                "client_id": "https://claude.example/client.json",
                "client_name": "Claude Code",
            },
        )

        async def _fake_find_run(request_key: str) -> dict[str, Any] | None:
            return stored_runs_by_key.get(request_key)

        find_run_mock = create_autospec(
            agent_tools.tl_db.find_run_by_request_key,
            spec_set=True,
            side_effect=_fake_find_run,
        )

        async def _fake_create_thread(**kwargs: Any) -> dict[str, Any]:
            created_threads.append(kwargs)
            return {"conversation_thread_id": kwargs["conversation_thread_id"]}

        create_thread_mock = create_autospec(
            agent_tools.conv_db.create_thread,
            spec_set=True,
            side_effect=_fake_create_thread,
        )

        async def _fake_dispatch(**kwargs: Any) -> tuple[int, dict[str, Any]]:
            dispatched_calls.append(kwargs)
            run_id = str(uuid4())
            stored_runs_by_key[kwargs["request_key"]] = {
                "conversation_thread_id": kwargs["thread_id"],
                "conversation_response_id": run_id,
                "user_id": kwargs["user_id"],
                "request_key": kwargs["request_key"],
            }
            return 200, {
                "status": "dispatched",
                "thread_id": kwargs["thread_id"],
                "run_id": run_id,
                "workspace_id": kwargs["workspace_id"],
            }

        dispatch_mock = create_autospec(
            agent_tools._dispatch_thread_message_asgi,
            spec_set=True,
            side_effect=_fake_dispatch,
        )

        monkeypatch.setattr(agent_tools.ws_db, "get_or_create_home_workspace", home_mock)
        monkeypatch.setattr(agent_tools, "_db_get_grant", grant_mock)
        monkeypatch.setattr(agent_tools.tl_db, "find_run_by_request_key", find_run_mock)
        monkeypatch.setattr(agent_tools.conv_db, "create_thread", create_thread_mock)
        monkeypatch.setattr(agent_tools, "_dispatch_thread_message_asgi", dispatch_mock)

        tokens = _bind_principal(
            user_id="ext-user-1",
            client_id="https://claude.example/client.json",
            grant_id=grant_id,
        )
        try:
            first_res = await mcp_env["server"].call_tool(
                "submit_research_task",
                {"prompt": "分析半导体毛利率变化", "idempotency_key": "req-001"},
            )
            second_res = await mcp_env["server"].call_tool(
                "submit_research_task",
                {"prompt": "分析半导体毛利率变化", "idempotency_key": "req-001"},
            )
            # Clear Redis idempotency cache to verify DB-layer request_key dedup also returns same task_id.
            for k in list(mcp_env["redis"].store.keys()):
                if k.startswith("dalton:mcp:idem:"):
                    del mcp_env["redis"].store[k]
            third_res = await mcp_env["server"].call_tool(
                "submit_research_task",
                {"prompt": "分析半导体毛利率变化", "idempotency_key": "req-001"},
            )
        finally:
            _unbind_principal(tokens)

        assert first_res.is_error is False
        first = _decode_result(first_res)
        assert first["role"] == "chief_of_staff"
        assert first["workspace_id"] == home_ws_id
        assert first["deduplicated"] is False
        assert first["status"] == "running"
        assert first["dalton_url"] == f"https://dalton.example.com/chat/{first['task_id']}"

        # Title prefix comes from OAuth grant client_name, never hardcoded ChatGPT.
        assert len(created_threads) == 1
        assert created_threads[0]["title"].startswith("[Claude Code] ")
        assert "chatgpt" not in created_threads[0]["title"].lower()
        assert created_threads[0]["metadata"]["origin_auth"] == "oauth"
        assert created_threads[0]["metadata"]["client_id"] == "https://claude.example/client.json"

        # Second call hits Redis idem cache -> same task_id, deduplicated=True, no 2nd dispatch.
        assert second_res.is_error is False
        second = _decode_result(second_res)
        assert second["task_id"] == first["task_id"]
        assert second["deduplicated"] is True

        # Third call hits DB request_key dedup after Redis eviction -> same task_id, deduplicated=True.
        assert third_res.is_error is False
        third = _decode_result(third_res)
        assert third["task_id"] == first["task_id"]
        assert third["deduplicated"] is True
        assert len(dispatched_calls) == 1

    @pytest.mark.asyncio
    async def test_submit_with_workspace_routes_to_analyst_and_fallback_mcp_prefix(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ws_id = str(uuid4())
        ws_guard = create_autospec(
            agent_tools.require_workspace_access,
            spec_set=True,
            return_value={"workspace_id": ws_id, "user_id": "ext-user-1"},
        )
        grant_mock = create_autospec(
            agent_tools._db_get_grant, spec_set=True, return_value=None
        )
        find_run_mock = create_autospec(
            agent_tools.tl_db.find_run_by_request_key, spec_set=True, return_value=None
        )
        created_threads: list[dict[str, Any]] = []

        async def _capture_thread(**kwargs: Any) -> dict[str, Any]:
            created_threads.append(kwargs)
            return {"conversation_thread_id": kwargs["conversation_thread_id"]}

        create_thread_mock = create_autospec(
            agent_tools.conv_db.create_thread,
            spec_set=True,
            side_effect=_capture_thread,
        )
        dispatch_mock = create_autospec(
            agent_tools._dispatch_thread_message_asgi,
            spec_set=True,
            return_value=(200, {"status": "dispatched", "run_id": str(uuid4())}),
        )

        monkeypatch.setattr(agent_tools, "require_workspace_access", ws_guard)
        monkeypatch.setattr(agent_tools, "_db_get_grant", grant_mock)
        monkeypatch.setattr(agent_tools.tl_db, "find_run_by_request_key", find_run_mock)
        monkeypatch.setattr(agent_tools.conv_db, "create_thread", create_thread_mock)
        monkeypatch.setattr(agent_tools, "_dispatch_thread_message_asgi", dispatch_mock)

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            res = await mcp_env["server"].call_tool(
                "submit_research_task",
                {"prompt": "更新季度营收拆解", "workspace_id": ws_id, "ticker": "NVDA"},
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is False
        data = _decode_result(res)
        assert data["role"] == "analyst"
        assert data["workspace_id"] == ws_id
        assert created_threads[0]["title"].startswith("[MCP] ")
        ws_guard.assert_awaited_once()


# ---------------------------------------------------------------------------
# 4. Long Text Pagination (offset_chars, section) & 24,000-char Response Cap
# ---------------------------------------------------------------------------


class TestLongTextPaginationAndCap:
    @pytest.mark.asyncio
    async def test_read_workspace_file_paginates_by_offset_chars(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ws_id = str(uuid4())
        long_text = "".join(f"[Line {i:04d}] " + ("A" * 80) + "\n" for i in range(400))
        assert len(long_text) > 35_000

        ws_guard = create_autospec(
            agent_tools.require_workspace_access,
            spec_set=True,
            return_value={"workspace_id": ws_id, "user_id": "ext-user-1"},
        )
        read_mock = create_autospec(
            agent_tools.workspace_files_crud.read_workspace_file,
            spec_set=True,
            return_value={
                "workspace_id": ws_id,
                "path": "reports/deep_dive.md",
                "content": long_text,
            },
        )
        monkeypatch.setattr(agent_tools, "require_workspace_access", ws_guard)
        monkeypatch.setattr(
            agent_tools.workspace_files_crud, "read_workspace_file", read_mock
        )

        reconstructed: list[str] = []
        offset = 0
        pages = 0
        tokens = _bind_principal(user_id="ext-user-1")
        try:
            while True:
                res = await mcp_env["server"].call_tool(
                    "read_workspace_file",
                    {
                        "workspace_id": ws_id,
                        "path": "reports/deep_dive.md",
                        "offset_chars": offset,
                        "max_chars": 12000,
                    },
                )
                assert res.is_error is False
                payload = _decode_result(res)
                assert len(json.dumps(payload, ensure_ascii=False)) <= guards.MAX_RESPONSE_CHARS
                reconstructed.append(payload["content"])
                pages += 1
                if not payload["truncated"]:
                    assert payload["next_offset_chars"] is None
                    break
                assert payload["next_offset_chars"] == offset + len(payload["content"])
                offset = payload["next_offset_chars"]
        finally:
            _unbind_principal(tokens)

        assert pages >= 3
        assert "".join(reconstructed) == long_text

    @pytest.mark.asyncio
    async def test_read_report_supports_toc_section_and_offset_pagination(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ws_id = str(uuid4())
        pub_id = str(uuid4())
        md_body = (
            "# 深度研究报告\n\n"
            "## 执行摘要\n\n核心观点与结论。\n\n"
            "## 估值分析\n\n" + ("估值模型细节说明。" * 800) + "\n\n"
            "## 风险提示\n\n宏观与竞争风险。"
        )
        pub_mock = create_autospec(
            agent_tools.pub_db.get_publication,
            spec_set=True,
            return_value={
                "publication_id": pub_id,
                "workspace_id": ws_id,
                "user_id": "ext-user-1",
                "title": "深度研究报告",
                "ticker": "AAPL",
                "audit_summary": {"summary": "核心摘要"},
            },
        )
        ws_guard = create_autospec(
            agent_tools.require_workspace_access,
            spec_set=True,
            return_value={"workspace_id": ws_id, "user_id": "ext-user-1"},
        )
        pub_text_mock = create_autospec(
            agent_tools._get_publication_text,
            spec_set=True,
            return_value=md_body,
        )
        monkeypatch.setattr(agent_tools.pub_db, "get_publication", pub_mock)
        monkeypatch.setattr(agent_tools, "require_workspace_access", ws_guard)
        monkeypatch.setattr(agent_tools, "_get_publication_text", pub_text_mock)

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            page1_res = await mcp_env["server"].call_tool(
                "read_report_or_card",
                {"item_id": f"pub:{pub_id}", "offset_chars": 0, "max_chars": 4000},
            )
            page1 = _decode_result(page1_res)
            assert page1["toc"] == ["执行摘要", "估值分析", "风险提示"]
            assert page1["truncated"] is True
            assert page1["next_offset_chars"] == 4000

            sec_res = await mcp_env["server"].call_tool(
                "read_report_or_card",
                {"item_id": f"pub:{pub_id}", "section": "风险提示"},
            )
            sec = _decode_result(sec_res)
            assert "宏观与竞争风险" in sec["content_slice"]
            assert "执行摘要" not in sec["content_slice"]
        finally:
            _unbind_principal(tokens)

    @pytest.mark.asyncio
    async def test_run_tool_enforces_24000_char_hard_cap(
        self, mcp_env: dict[str, Any]
    ) -> None:
        async def _huge_fn() -> dict[str, Any]:
            return {"content": "X" * 50_000, "offset_chars": 0}

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            out = await guards.run_tool(
                "huge_test_tool",
                scope="agent:read",
                kind="read",
                args_summary={},
                fn=_huge_fn,
            )
        finally:
            _unbind_principal(tokens)

        assert isinstance(out, dict)
        assert out["truncated"] is True
        assert len(json.dumps(out, ensure_ascii=False)) <= guards.MAX_RESPONSE_CHARS


# ---------------------------------------------------------------------------
# 5. Rate Limiting, Redis Outage Fail-Closed, Audit Resilience & Scope Check
# ---------------------------------------------------------------------------


class TestGuardsRateLimitAuditAndScope:
    @pytest.mark.asyncio
    async def test_rate_limit_returns_structured_retry_after_s(
        self, mcp_env: dict[str, Any]
    ) -> None:
        # Exhaust external global per-minute budget (45 calls/min).
        tokens = _bind_principal(user_id="ext-rl-user")
        try:
            last_res: Any = None
            for _ in range(46):
                last_res = await guards.run_tool(
                    "rl_probe",
                    scope="agent:read",
                    kind="read",
                    args_summary={},
                    fn=AsyncMock(return_value={"ok": True}),
                )
        finally:
            _unbind_principal(tokens)

        assert isinstance(last_res, CallToolResult)
        assert last_res.is_error is True
        body = _decode_result(last_res)
        assert body["error"] == "rate_limited"
        assert isinstance(body["retry_after_s"], int) and body["retry_after_s"] >= 1
        assert body["retryable"] is True

    @pytest.mark.asyncio
    async def test_redis_unavailable_rejects_external_task_and_paid_requests(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        broken_cache = _FakeCacheWrapper(_FakeRedisClient(fail=True), enabled=True)
        monkeypatch.setattr(guards, "get_cache_client", lambda: broken_cache)

        fn_mock = AsyncMock(return_value={"ok": True})
        tokens = _bind_principal(user_id="ext-user-1")
        try:
            task_res = await guards.run_tool(
                "submit_research_task",
                scope="agent:run",
                kind="task",
                args_summary={},
                fn=fn_mock,
            )
            paid_res = await guards.run_tool(
                "paid_doc_read",
                scope="data:read",
                kind="paid",
                args_summary={},
                fn=fn_mock,
            )
            read_res = await guards.run_tool(
                "list_workspaces",
                scope="agent:read",
                kind="read",
                args_summary={},
                fn=fn_mock,
            )
        finally:
            _unbind_principal(tokens)

        assert isinstance(task_res, CallToolResult) and task_res.is_error is True
        assert _decode_result(task_res)["error"] == "rate_limit_unavailable"
        assert _decode_result(task_res)["retry_after_s"] == 30

        assert isinstance(paid_res, CallToolResult) and paid_res.is_error is True
        assert _decode_result(paid_res)["error"] == "rate_limit_unavailable"

        # Read-only external call still succeeds in degraded mode.
        assert isinstance(read_res, dict) and read_res == {"ok": True}
        assert fn_mock.await_count == 1

    @pytest.mark.asyncio
    async def test_audit_write_failure_does_not_affect_tool_response(
        self,
        mcp_env: dict[str, Any],
    ) -> None:
        failing_audit = mcp_env["audit_mock"]
        failing_audit.side_effect = RuntimeError("postgres audit table unavailable")

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            res = await guards.run_tool(
                "get_portfolio",
                scope="agent:read",
                kind="read",
                args_summary={"api_key": "secret-should-redact", "note": "x" * 500},
                fn=AsyncMock(return_value={"holdings": [], "updated_at": None}),
            )
            await guards.flush_audit_tasks()
        finally:
            _unbind_principal(tokens)

        assert isinstance(res, dict)
        assert res == {"holdings": [], "updated_at": None}
        failing_audit.assert_awaited_once()
        written_record = failing_audit.await_args.args[0]
        assert written_record["args_summary"]["api_key"] == "[REDACTED]"
        assert "sha256" in written_record["args_summary"]["note"]

    @pytest.mark.asyncio
    async def test_insufficient_scope_is_rejected_and_audited(
        self, mcp_env: dict[str, Any]
    ) -> None:
        fn_mock = AsyncMock(return_value={"should": "not run"})
        tokens = _bind_principal(user_id="ext-user-1", scopes=("agent:read",))
        try:
            res = await guards.run_tool(
                "submit_research_task",
                scope="agent:run",
                kind="task",
                args_summary={"prompt": "test"},
                fn=fn_mock,
            )
            await guards.flush_audit_tasks()
        finally:
            _unbind_principal(tokens)

        assert isinstance(res, CallToolResult) and res.is_error is True
        body = _decode_result(res)
        assert body["error"] == "insufficient_scope"
        assert body["retryable"] is False
        fn_mock.assert_not_called()
        assert mcp_env["audit_records"][-1]["status"] == "forbidden"
        assert mcp_env["audit_records"][-1]["error_code"] == "insufficient_scope"

    @pytest.mark.asyncio
    async def test_internal_exception_does_not_leak_details(
        self, mcp_env: dict[str, Any]
    ) -> None:
        async def _boom() -> dict[str, Any]:
            raise RuntimeError("SELECT * FROM secret_table password=leak")

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            res = await guards.run_tool(
                "list_workspaces",
                scope="agent:read",
                kind="read",
                args_summary={},
                fn=_boom,
            )
        finally:
            _unbind_principal(tokens)

        assert isinstance(res, CallToolResult) and res.is_error is True
        body = _decode_result(res)
        assert body["error"] == "internal_error"
        assert "secret_table" not in body["message"]
        assert "password=leak" not in body["message"]

    @pytest.mark.asyncio
    async def test_timeout_returns_structured_timeout_error(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(guards, "TOOL_TIMEOUT_SECONDS", 0.05)

        async def _slow() -> dict[str, Any]:
            await asyncio.sleep(0.5)
            return {"ok": True}

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            res = await guards.run_tool(
                "list_workspaces",
                scope="agent:read",
                kind="read",
                args_summary={},
                fn=_slow,
            )
            await guards.flush_audit_tasks()
        finally:
            _unbind_principal(tokens)

        assert isinstance(res, CallToolResult) and res.is_error is True
        body = _decode_result(res)
        assert body["error"] == "timeout"
        assert body["retryable"] is True
        assert mcp_env["audit_records"][-1]["status"] == "timeout"


# ---------------------------------------------------------------------------
# 6. Additional Agent Tool Contract Smoke Tests (status, result, watchlist, portfolio)
# ---------------------------------------------------------------------------


class TestAdditionalAgentTools:
    @pytest.mark.asyncio
    async def test_get_task_status_and_result_enforce_thread_access(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        tid = str(uuid4())
        ws_id = str(uuid4())
        rid = str(uuid4())
        thread_guard = create_autospec(
            agent_tools.require_thread_access, spec_set=True, return_value="ext-user-1"
        )
        get_thread_mock = create_autospec(
            agent_tools.conv_db.get_thread_by_id,
            spec_set=True,
            return_value={"conversation_thread_id": tid, "workspace_id": ws_id},
        )
        runtime_mock = create_autospec(
            agent_tools.read_thread_runtime_status,
            spec_set=True,
            return_value={
                "status": "completed",
                "run_id": rid,
                "active_tasks": [],
                "progress": None,
            },
        )
        latest_mock = create_autospec(
            agent_tools.tl_db.get_latest_attempt,
            spec_set=True,
            return_value={
                "conversation_response_id": rid,
                "created_at": datetime(2026, 12, 3, 1, 0, 0, tzinfo=timezone.utc),
                "completed_at": datetime(2026, 12, 3, 1, 2, 0, tzinfo=timezone.utc),
                "replay_facts": {"deliverables": [{"path": "reports/nvda.md", "size_bytes": 1024}]},
            },
        )
        extract_mock = create_autospec(
            agent_tools.extract_text_from_thread,
            spec_set=True,
            return_value=ThreadOutput(
                workspace_id=ws_id,
                status="completed",
                text="full text",
                answer="最终研究结论正文。",
            ),
        )
        monkeypatch.setattr(agent_tools, "require_thread_access", thread_guard)
        monkeypatch.setattr(agent_tools.conv_db, "get_thread_by_id", get_thread_mock)
        monkeypatch.setattr(agent_tools, "read_thread_runtime_status", runtime_mock)
        monkeypatch.setattr(agent_tools.tl_db, "get_latest_attempt", latest_mock)
        monkeypatch.setattr(agent_tools, "extract_text_from_thread", extract_mock)

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            st_res = await mcp_env["server"].call_tool("get_task_status", {"task_id": tid})
            rs_res = await mcp_env["server"].call_tool("get_task_result", {"task_id": tid})
        finally:
            _unbind_principal(tokens)

        assert st_res.is_error is False
        st = _decode_result(st_res)
        assert st["status"] == "completed"
        assert st["elapsed_s"] == 120
        assert st["dalton_url"] == f"https://dalton.example.com/chat/{tid}"

        assert rs_res.is_error is False
        rs = _decode_result(rs_res)
        assert rs["answer_slice"] == "最终研究结论正文。"
        assert rs["deliverables"] == [{"path": "reports/nvda.md", "size_bytes": 1024}]
        assert thread_guard.await_count == 2

    @pytest.mark.asyncio
    async def test_get_watchlist_and_get_portfolio_scope_to_caller(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cov_mock = create_autospec(
            agent_tools.coverage_service.list_user_coverage_summary,
            spec_set=True,
            return_value={
                "core": [
                    {"ticker": "NVDA", "market": "US", "name": "NVIDIA", "notes": "Core AI"}
                ],
                "watch": [],
                "radar": [],
            },
        )
        port_mock = create_autospec(
            agent_tools.portfolio_db.get_user_portfolio,
            spec_set=True,
            return_value=[
                {
                    "symbol": "AAPL",
                    "name": "Apple Inc.",
                    "quantity": Decimal("10"),
                    "average_cost": Decimal("200"),
                    "notes": "Long term",
                    "updated_at": datetime(2026, 12, 3, 2, 0, 0, tzinfo=timezone.utc),
                }
            ],
        )
        monkeypatch.setattr(
            agent_tools.coverage_service, "list_user_coverage_summary", cov_mock
        )
        monkeypatch.setattr(agent_tools.portfolio_db, "get_user_portfolio", port_mock)

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            wl_res = await mcp_env["server"].call_tool("get_watchlist", {})
            pf_res = await mcp_env["server"].call_tool("get_portfolio", {})
        finally:
            _unbind_principal(tokens)

        assert wl_res.is_error is False
        wl = _decode_result(wl_res)
        assert wl["watchlists"][0]["items"][0]["symbol"] == "NVDA"
        cov_mock.assert_awaited_once_with("ext-user-1")

        assert pf_res.is_error is False
        pf = _decode_result(pf_res)
        assert pf["holdings"][0]["symbol"] == "AAPL"
        assert pf["holdings"][0]["weight_pct"] == 100.0
        port_mock.assert_awaited_once_with("ext-user-1")
