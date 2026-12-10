"""Unit tests for MCP gateway Step 2: guards, migration d071, and 13 agent tools."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, create_autospec
from uuid import UUID, uuid4

import httpx
import pytest
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from fastapi import FastAPI, HTTPException
from mcp.types import CallToolResult

from src.dalton.mcp_gateway import agent_tools, guards, server as mcp_server_mod
from src.dalton.monitors.models import MonitorRecord, SharedDocumentRecord
from src.server.auth.oauth_resource import OAuthPrincipal
from src.server.dependencies.principal import Principal
from src.server.models.chat import ChatRequest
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

    async def release_lock(self, key: str, token: str) -> None:
        if not self.enabled or not self.client or self.client.fail:
            return
        if self.client.store.get(key) == token:
            self.client.store.pop(key, None)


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


def _make_shared_doc(
    *,
    doc_id: str,
    artifact_id: str,
    owner_user_id: str,
    visibility: str,
    title: str = "Shared Doc",
    member_user_ids: tuple[str, ...] = (),
) -> SharedDocumentRecord:
    now = datetime.now(timezone.utc)
    return SharedDocumentRecord(
        doc_id=doc_id,
        artifact_id=artifact_id,
        owner_user_id=owner_user_id,
        title=title,
        visibility=visibility,  # type: ignore[arg-type]
        published_seq=1,
        keep_updated=False,
        acl_revision=1,
        created_at=now,
        updated_at=now,
        artifact_code=f"doc-{doc_id}",
        workspace_id=str(uuid4()),
        entry_path="shared.md",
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

    open_execs_mock = create_autospec(
        guards._open_automation_executions_of_user, spec_set=True, return_value=[]
    )
    monkeypatch.setattr(guards, "_open_automation_executions_of_user", open_execs_mock)

    sandbox_if_running_mock = create_autospec(
        agent_tools.sandbox_if_running, spec_set=True, return_value=None
    )
    monkeypatch.setattr(agent_tools, "sandbox_if_running", sandbox_if_running_mock)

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
        "open_execs_mock": open_execs_mock,
        "sandbox_if_running_mock": sandbox_if_running_mock,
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
        heads = script_dir.get_heads()
        assert len(heads) == 1, f"Expected single Dalton migration head, got {heads}"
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
        # Even if list_monitors_for_user returned company/members rows — including ones
        # owned by the external user — external allowlist permits only own and public.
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
                    "monitor_id": "mon-members-own-1",
                    "slug": "members-own-board",
                    "title": "Members Own Board",
                    "owner_user_id": "ext-user-1",
                    "visibility": "members",
                    "updated_at": "2026-12-03T01:30:00+00:00",
                },
                {
                    "monitor_id": "mon-public-1",
                    "slug": "public-board",
                    "title": "Public Board",
                    "owner_user_id": "admin-1",
                    "visibility": "public",
                    "updated_at": "2026-12-03T02:00:00+00:00",
                },
                {
                    "monitor_id": "mon-own-1",
                    "slug": "own-board",
                    "title": "Own Board",
                    "owner_user_id": "ext-user-1",
                    "visibility": "own",
                    "updated_at": "2026-12-03T01:50:00+00:00",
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
                },
                {
                    "doc_id": "d-2",
                    "artifact_id": "art-members-own-1",
                    "artifact_code": "c2",
                    "title": "Own Members Doc",
                    "owner_user_id": "ext-user-1",
                    "visibility": "members",
                    "updated_at": "2026-12-03T01:20:00+00:00",
                },
                {
                    "doc_id": "d-3",
                    "artifact_id": "art-own-1",
                    "artifact_code": "c3",
                    "title": "Own Doc",
                    "owner_user_id": "ext-user-1",
                    "visibility": "own",
                    "updated_at": "2026-12-03T01:40:00+00:00",
                },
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

        # Direct read of company or owner's members monitor/doc must be refused for
        # external accounts BEFORE reaching can_view_* (no owner exception).
        # Reading an own monitor still runs can_view_monitor.
        company_mon = _make_monitor(
            monitor_id="mon-company-1",
            slug="internal-board",
            owner_user_id="internal-owner",
            visibility="company",
            title="Internal Board",
        )
        members_own_mon = _make_monitor(
            monitor_id="mon-members-own-1",
            slug="members-own-board",
            owner_user_id="ext-user-1",
            visibility="members",
            title="Members Own Board",
        )
        other_own_mon = _make_monitor(
            monitor_id="mon-other-own-1",
            slug="other-own-board",
            owner_user_id="other-user",
            visibility="own",
            title="Other Own Board",
        )
        monitors_by_id = {
            "mon-company-1": company_mon,
            "mon-members-own-1": members_own_mon,
            "mon-other-own-1": other_own_mon,
        }
        get_mon_mock = create_autospec(
            agent_tools.monitor_db.get_monitor_by_id,
            spec_set=True,
            side_effect=lambda mid: monitors_by_id.get(mid),
        )
        can_view_mock = create_autospec(
            agent_tools.can_view_monitor,
            spec_set=True,
            return_value=False,
        )
        members_own_doc = _make_shared_doc(
            doc_id="d-2",
            artifact_id="art-members-own-1",
            owner_user_id="ext-user-1",
            visibility="members",
            title="Own Members Doc",
        )
        get_doc_mock = create_autospec(
            agent_tools.shared_documents.get_shared_document_by_artifact_id,
            spec_set=True,
            return_value=members_own_doc,
        )
        can_view_doc_mock = create_autospec(
            agent_tools.shared_documents.can_view_shared_document,
            spec_set=True,
            return_value=True,
        )
        monkeypatch.setattr(agent_tools.monitor_db, "get_monitor_by_id", get_mon_mock)
        monkeypatch.setattr(agent_tools, "can_view_monitor", can_view_mock)
        monkeypatch.setattr(
            agent_tools.shared_documents,
            "get_shared_document_by_artifact_id",
            get_doc_mock,
        )
        monkeypatch.setattr(
            agent_tools.shared_documents,
            "can_view_shared_document",
            can_view_doc_mock,
        )

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            list_res = await mcp_env["server"].call_tool(
                "list_reports_and_cards", {"kind": "monitor"}
            )
            read_company_res = await mcp_env["server"].call_tool(
                "read_report_or_card", {"item_id": "mon:mon-company-1"}
            )
            read_members_own_res = await mcp_env["server"].call_tool(
                "read_report_or_card", {"item_id": "mon:mon-members-own-1"}
            )
            read_members_doc_res = await mcp_env["server"].call_tool(
                "read_report_or_card", {"item_id": "doc:art-members-own-1"}
            )
            read_other_own_res = await mcp_env["server"].call_tool(
                "read_report_or_card", {"item_id": "mon:mon-other-own-1"}
            )
        finally:
            _unbind_principal(tokens)

        assert list_res.is_error is False
        listed = _decode_result(list_res)
        item_ids = [it["item_id"] for it in listed["items"]]
        assert item_ids == ["mon:mon-public-1", "mon:mon-own-1", "doc:art-own-1"]

        assert read_company_res.is_error is True
        assert _decode_result(read_company_res)["error"] == "not_found"
        assert read_members_own_res.is_error is True
        assert _decode_result(read_members_own_res)["error"] == "not_found"
        assert read_members_doc_res.is_error is True
        assert _decode_result(read_members_doc_res)["error"] == "not_found"
        can_view_doc_mock.assert_not_awaited()

        # own visibility passed the external allowlist and then reached can_view_monitor.
        assert read_other_own_res.is_error is True
        assert _decode_result(read_other_own_res)["error"] == "not_found"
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

        async def _fake_get_thread(tid: str) -> dict[str, Any] | None:
            for t in created_threads:
                if t["conversation_thread_id"] == tid:
                    return {
                        "conversation_thread_id": tid,
                        "workspace_id": t["workspace_id"],
                        "user_id": t["user_id"],
                        "metadata": t.get("metadata") or {},
                    }
            return None

        get_thread_mock = create_autospec(
            agent_tools.conv_db.get_thread_by_id,
            spec_set=True,
            side_effect=_fake_get_thread,
        )

        monkeypatch.setattr(agent_tools.ws_db, "get_or_create_home_workspace", home_mock)
        monkeypatch.setattr(agent_tools, "_db_get_grant", grant_mock)
        monkeypatch.setattr(agent_tools.tl_db, "find_run_by_request_key", find_run_mock)
        monkeypatch.setattr(agent_tools.conv_db, "create_thread", create_thread_mock)
        monkeypatch.setattr(agent_tools.conv_db, "get_thread_by_id", get_thread_mock)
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

    async def _submit_with_dispatch(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        *,
        dispatch_result: tuple[int, dict[str, Any]] | None = None,
        dispatch_exc: BaseException | None = None,
        delete_side_effect: Any = None,
    ) -> tuple[CallToolResult, Any, list[dict[str, Any]]]:
        ws_id = str(uuid4())
        created_threads: list[dict[str, Any]] = []

        async def _capture_thread(**kwargs: Any) -> dict[str, Any]:
            created_threads.append(kwargs)
            return {"conversation_thread_id": kwargs["conversation_thread_id"]}

        monkeypatch.setattr(
            agent_tools,
            "require_workspace_access",
            create_autospec(
                agent_tools.require_workspace_access,
                spec_set=True,
                return_value={"workspace_id": ws_id, "user_id": "ext-user-1"},
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "_db_get_grant",
            create_autospec(agent_tools._db_get_grant, spec_set=True, return_value=None),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "find_run_by_request_key",
            create_autospec(
                agent_tools.tl_db.find_run_by_request_key, spec_set=True, return_value=None
            ),
        )
        monkeypatch.setattr(
            agent_tools.conv_db,
            "create_thread",
            create_autospec(
                agent_tools.conv_db.create_thread, spec_set=True, side_effect=_capture_thread
            ),
        )
        delete_mock = create_autospec(
            agent_tools.conv_db.delete_unused_thread,
            spec_set=True,
            return_value=True,
            side_effect=delete_side_effect,
        )
        monkeypatch.setattr(agent_tools.conv_db, "delete_unused_thread", delete_mock)
        dispatch_mock = create_autospec(
            agent_tools._dispatch_thread_message_asgi,
            spec_set=True,
            return_value=dispatch_result,
            side_effect=dispatch_exc,
        )
        monkeypatch.setattr(agent_tools, "_dispatch_thread_message_asgi", dispatch_mock)

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            res = await mcp_env["server"].call_tool(
                "submit_research_task",
                {"prompt": "更新季度营收拆解", "workspace_id": ws_id},
            )
        finally:
            _unbind_principal(tokens)
        return res, delete_mock, created_threads

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status_code", "expected_error"),
        [
            (403, "forbidden"),
            (429, "rate_limited"),
            (503, "service_unavailable"),
            (500, "dispatch_failed"),
            (400, "dispatch_failed"),
        ],
    )
    async def test_refused_dispatch_removes_empty_thread_and_maps_error(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        status_code: int,
        expected_error: str,
    ) -> None:
        res, delete_mock, created_threads = await self._submit_with_dispatch(
            mcp_env, monkeypatch, dispatch_result=(status_code, {"detail": "refused"})
        )

        assert res.is_error is True
        assert _decode_result(res)["error"] == expected_error
        assert len(created_threads) == 1
        delete_mock.assert_awaited_once()
        assert delete_mock.await_args.args == (created_threads[0]["conversation_thread_id"],)
        assert delete_mock.await_args.kwargs["request_key"]

    @pytest.mark.asyncio
    async def test_hanging_cleanup_still_returns_mapped_refusal(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(guards, "_REFUSED_THREAD_CLEANUP_TIMEOUT_S", 0.05)

        async def _hang(conversation_thread_id: str, *, request_key: str) -> bool:
            await asyncio.Event().wait()
            return True

        res, delete_mock, _ = await self._submit_with_dispatch(
            mcp_env,
            monkeypatch,
            dispatch_result=(403, {"detail": "no model source"}),
            delete_side_effect=_hang,
        )
        assert res.is_error is True
        assert _decode_result(res)["error"] == "forbidden"
        delete_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_dispatch_409_keeps_thread(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        res, delete_mock, _ = await self._submit_with_dispatch(
            mcp_env, monkeypatch, dispatch_result=(409, {"detail": "busy"})
        )
        assert res.is_error is True
        assert _decode_result(res)["error"] == "conflict"
        delete_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_dispatch_timeout_keeps_thread(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        res, delete_mock, _ = await self._submit_with_dispatch(
            mcp_env, monkeypatch, dispatch_exc=httpx.ReadTimeout("slow")
        )
        assert res.is_error is True
        delete_mock.assert_not_awaited()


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
        self, mcp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Exhaust external global per-minute budget (45 calls/min). The minute
        # queue waits once (sleep stubbed, clock unchanged) and then answers.
        monkeypatch.setattr(guards.asyncio, "sleep", create_autospec(guards.asyncio.sleep))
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


# ---------------------------------------------------------------------------
# 7. Round-2 Review Fixes Coverage (Items 1–10)
# ---------------------------------------------------------------------------


class TestReviewRound2Fixes:
    @pytest.mark.asyncio
    async def test_submit_validates_uuid5_request_key_through_real_chat_request_model(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 1: real ASGI dispatch + ChatRequest model validation (no dispatch mock)."""
        home_ws_id = str(uuid4())
        captured_bodies: list[ChatRequest] = []
        stored_runs: dict[str, dict[str, Any]] = {}

        mini_app = FastAPI()

        @mini_app.post("/api/v1/threads/{thread_id}/messages")
        async def _messages_endpoint(thread_id: str, body: ChatRequest) -> dict[str, Any]:
            captured_bodies.append(body)
            rid = str(uuid4())
            assert body.request_key is not None
            stored_runs[body.request_key] = {
                "conversation_thread_id": thread_id,
                "conversation_response_id": rid,
                "user_id": "ext-user-1",
                "request_key": body.request_key,
            }
            return {
                "status": "dispatched",
                "thread_id": thread_id,
                "run_id": rid,
                "workspace_id": body.workspace_id,
            }

        monkeypatch.setattr(agent_tools, "_get_asgi_app", lambda: mini_app)
        monkeypatch.setattr(
            agent_tools.ws_db,
            "get_or_create_home_workspace",
            create_autospec(
                agent_tools.ws_db.get_or_create_home_workspace,
                spec_set=True,
                return_value={"workspace_id": home_ws_id, "user_id": "ext-user-1"},
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "_db_get_grant",
            create_autospec(agent_tools._db_get_grant, spec_set=True, return_value=None),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "find_run_by_request_key",
            create_autospec(
                agent_tools.tl_db.find_run_by_request_key,
                spec_set=True,
                side_effect=lambda rk: stored_runs.get(rk),
            ),
        )
        monkeypatch.setattr(
            agent_tools.conv_db,
            "get_thread_by_id",
            create_autospec(
                agent_tools.conv_db.get_thread_by_id,
                spec_set=True,
                side_effect=lambda tid: {
                    "conversation_thread_id": tid,
                    "workspace_id": home_ws_id,
                    "user_id": "ext-user-1",
                    "metadata": {"role": "chief_of_staff"},
                },
            ),
        )
        monkeypatch.setattr(
            agent_tools.conv_db,
            "create_thread",
            create_autospec(
                agent_tools.conv_db.create_thread,
                spec_set=True,
                side_effect=lambda **kw: {"conversation_thread_id": kw["conversation_thread_id"]},
            ),
        )

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            explicit_res = await mcp_env["server"].call_tool(
                "submit_research_task",
                {"prompt": "深度复盘光模块产业链", "idempotency_key": "client-key-42"},
            )
            implicit_res = await mcp_env["server"].call_tool(
                "submit_research_task",
                {"prompt": "对比两家晶圆代工厂资本开支"},
            )
        finally:
            _unbind_principal(tokens)

        assert explicit_res.is_error is False
        assert implicit_res.is_error is False
        assert len(captured_bodies) == 2

        explicit_rk = captured_bodies[0].request_key
        implicit_rk = captured_bodies[1].request_key
        assert explicit_rk is not None and UUID(explicit_rk).version == 5
        assert implicit_rk is not None and UUID(implicit_rk).version == 5
        expected_explicit = agent_tools._compute_request_key(
            user_id="ext-user-1",
            tool_name="submit_research_task",
            idempotency_key="client-key-42",
            implicit_parts=(),
        )
        assert explicit_rk == expected_explicit

    @pytest.mark.asyncio
    async def test_pending_idem_lock_returns_retryable_conflict_without_reexec_or_quota(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 2: pending: lock returns retryable conflict; retries do not burn daily quota."""
        home_ws_id = str(uuid4())
        aid = str(uuid4())
        monkeypatch.setattr(agent_tools, "_IDEM_WAIT_SECONDS", 0.03)
        monkeypatch.setattr(agent_tools, "_IDEM_POLL_INTERVAL_SECONDS", 0.01)

        monkeypatch.setattr(
            agent_tools.ws_db,
            "get_or_create_home_workspace",
            create_autospec(
                agent_tools.ws_db.get_or_create_home_workspace,
                spec_set=True,
                return_value={"workspace_id": home_ws_id, "user_id": "ext-user-1"},
            ),
        )
        dispatch_mock = create_autospec(
            agent_tools._dispatch_thread_message_asgi, spec_set=True
        )
        monkeypatch.setattr(agent_tools, "_dispatch_thread_message_asgi", dispatch_mock)

        # Pre-seed an in-flight pending: lock for submit_research_task.
        rk_submit = agent_tools._compute_request_key(
            user_id="ext-user-1",
            tool_name="submit_research_task",
            idempotency_key="inflight-1",
            implicit_parts=(home_ws_id, "", "test prompt"),
        )
        mcp_env["redis"].store[f"dalton:mcp:idem:{rk_submit}"] = "pending:owner-abc"

        # Pre-seed an in-flight pending: lock for run_automation.
        rk_auto = agent_tools._compute_request_key(
            user_id="ext-user-1",
            tool_name="run_automation",
            idempotency_key="auto-inflight-1",
            implicit_parts=(aid,),
        )
        mcp_env["redis"].store[f"dalton:mcp:idem:{rk_auto}"] = "pending:owner-xyz"
        monkeypatch.setattr(
            agent_tools.auto_db,
            "get_automation",
            create_autospec(
                agent_tools.auto_db.get_automation,
                spec_set=True,
                return_value={
                    "automation_id": aid,
                    "user_id": "ext-user-1",
                    "scope": "personal",
                    "name": "Daily",
                },
            ),
        )
        trigger_mock = create_autospec(
            agent_tools.automation_lifecycle.trigger_automation, spec_set=True
        )
        monkeypatch.setattr(
            agent_tools.automation_lifecycle, "trigger_automation", trigger_mock
        )

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            sub_res = await mcp_env["server"].call_tool(
                "submit_research_task",
                {"prompt": "test prompt", "idempotency_key": "inflight-1"},
            )
            auto_res = await mcp_env["server"].call_tool(
                "run_automation",
                {"automation_id": aid, "idempotency_key": "auto-inflight-1"},
            )
        finally:
            _unbind_principal(tokens)

        assert sub_res.is_error is True
        sub_err = _decode_result(sub_res)
        assert sub_err["error"] == "conflict"
        assert sub_err["retryable"] is True
        dispatch_mock.assert_not_called()
        assert mcp_env["redis"].store[f"dalton:mcp:idem:{rk_submit}"] == "pending:owner-abc"

        assert auto_res.is_error is True
        auto_err = _decode_result(auto_res)
        assert auto_err["error"] == "conflict"
        assert auto_err["retryable"] is True
        trigger_mock.assert_not_called()
        assert mcp_env["redis"].store[f"dalton:mcp:idem:{rk_auto}"] == "pending:owner-xyz"

        # Daily task quota was never incremented on pending conflicts.
        quota_keys = [k for k in mcp_env["redis"].store if ":quota:task:" in k]
        assert quota_keys == []

    @pytest.mark.asyncio
    async def test_dedup_retry_skips_daily_quota_and_run_automation_reads_execution_task_id(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 2: retries hit receipt before charging daily quota; run_automation reads execution row."""
        home_ws_id = str(uuid4())
        stored_runs: dict[str, dict[str, Any]] = {}

        monkeypatch.setattr(
            agent_tools.ws_db,
            "get_or_create_home_workspace",
            create_autospec(
                agent_tools.ws_db.get_or_create_home_workspace,
                spec_set=True,
                return_value={"workspace_id": home_ws_id, "user_id": "ext-user-1"},
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "_db_get_grant",
            create_autospec(agent_tools._db_get_grant, spec_set=True, return_value=None),
        )
        monkeypatch.setattr(
            agent_tools.conv_db,
            "create_thread",
            create_autospec(
                agent_tools.conv_db.create_thread,
                spec_set=True,
                side_effect=lambda **kw: {"conversation_thread_id": kw["conversation_thread_id"]},
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "find_run_by_request_key",
            create_autospec(
                agent_tools.tl_db.find_run_by_request_key,
                spec_set=True,
                side_effect=lambda rk: stored_runs.get(rk),
            ),
        )
        monkeypatch.setattr(
            agent_tools.conv_db,
            "get_thread_by_id",
            create_autospec(
                agent_tools.conv_db.get_thread_by_id,
                spec_set=True,
                side_effect=lambda tid: {
                    "conversation_thread_id": tid,
                    "workspace_id": home_ws_id,
                    "user_id": "ext-user-1",
                    "metadata": {"role": "chief_of_staff"},
                },
            ),
        )

        async def _fake_dispatch(**kw: Any) -> tuple[int, dict[str, Any]]:
            rid = str(uuid4())
            stored_runs[kw["request_key"]] = {
                "conversation_thread_id": kw["thread_id"],
                "conversation_response_id": rid,
                "user_id": kw["user_id"],
                "request_key": kw["request_key"],
            }
            return 200, {"thread_id": kw["thread_id"], "run_id": rid}

        monkeypatch.setattr(
            agent_tools,
            "_dispatch_thread_message_asgi",
            create_autospec(
                agent_tools._dispatch_thread_message_asgi,
                spec_set=True,
                side_effect=_fake_dispatch,
            ),
        )

        aid = str(uuid4())
        exec_id = str(uuid4())
        stale_auto_tid = str(uuid4())
        actual_exec_tid = str(uuid4())
        monkeypatch.setattr(
            agent_tools.auto_db,
            "get_automation",
            create_autospec(
                agent_tools.auto_db.get_automation,
                spec_set=True,
                return_value={
                    "automation_id": aid,
                    "user_id": "ext-user-1",
                    "scope": "personal",
                    "conversation_thread_id": stale_auto_tid,
                },
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "enforce_maintenance_admission_for_automation",
            create_autospec(
                agent_tools.enforce_maintenance_admission_for_automation,
                spec_set=True,
                return_value=None,
            ),
        )
        monkeypatch.setattr(
            agent_tools.automation_lifecycle,
            "trigger_automation",
            create_autospec(
                agent_tools.automation_lifecycle.trigger_automation,
                spec_set=True,
                return_value={"execution_id": exec_id, "automation_id": aid, "status": "triggered"},
            ),
        )
        exec_lookup_mock = create_autospec(
            agent_tools.exec_db.get_execution_for_settlement,
            spec_set=True,
            return_value={
                "automation_execution_id": exec_id,
                "automation_id": aid,
                "status": "running",
                "conversation_thread_id": actual_exec_tid,
            },
        )
        monkeypatch.setattr(
            agent_tools.exec_db, "get_execution_for_settlement", exec_lookup_mock
        )

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            r1 = await mcp_env["server"].call_tool(
                "submit_research_task",
                {"prompt": "梳理电力设备出口", "idempotency_key": "q-key-1"},
            )
            # Retry hitting Redis cache
            r2 = await mcp_env["server"].call_tool(
                "submit_research_task",
                {"prompt": "梳理电力设备出口", "idempotency_key": "q-key-1"},
            )
            # Evict Redis idem key so 3rd retry hits Postgres request_key dedup
            for k in [k for k in mcp_env["redis"].store if k.startswith("dalton:mcp:idem:")]:
                del mcp_env["redis"].store[k]
            r3 = await mcp_env["server"].call_tool(
                "submit_research_task",
                {"prompt": "梳理电力设备出口", "idempotency_key": "q-key-1"},
            )
            quota_after_submit = sum(
                int(v) for k, v in mcp_env["redis"].store.items() if ":quota:task:" in k
            )

            a1 = await mcp_env["server"].call_tool(
                "run_automation",
                {"automation_id": aid, "idempotency_key": "auto-q-1"},
            )
            a2 = await mcp_env["server"].call_tool(
                "run_automation",
                {"automation_id": aid, "idempotency_key": "auto-q-1"},
            )
            quota_after_auto = sum(
                int(v) for k, v in mcp_env["redis"].store.items() if ":quota:task:" in k
            )
        finally:
            _unbind_principal(tokens)

        assert r1.is_error is False and _decode_result(r1)["deduplicated"] is False
        assert r2.is_error is False and _decode_result(r2)["deduplicated"] is True
        assert r3.is_error is False and _decode_result(r3)["deduplicated"] is True
        assert quota_after_submit == 1

        assert a1.is_error is False
        a1_body = _decode_result(a1)
        assert a1_body["execution_id"] == exec_id
        assert a1_body["task_id"] == actual_exec_tid
        assert a1_body["task_id"] != stale_auto_tid
        assert a1_body["dalton_url"] == f"https://dalton.example.com/chat/{actual_exec_tid}"
        exec_lookup_mock.assert_awaited_once_with(exec_id)

        assert a2.is_error is False and _decode_result(a2)["deduplicated"] is True
        assert quota_after_auto == 2

    @pytest.mark.asyncio
    async def test_concurrent_task_submissions_serialized_by_redis_lock(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 3: concurrent submissions for same account cannot bypass concurrency cap."""
        home_ws_id = str(uuid4())
        # Pin the external cap at 2; start with 1 active run so only 1 of 2 concurrent calls fits.
        monkeypatch.setitem(guards._TASK_MAX_CONCURRENT, "external", 2)
        active_runs: list[dict[str, Any]] = [{"conversation_response_id": str(uuid4())}]
        mcp_env["open_runs_mock"].side_effect = lambda _uid: list(active_runs)
        monkeypatch.setattr(guards, "_TASK_LOCK_POLL_SECONDS", 0.01)

        monkeypatch.setattr(
            agent_tools.ws_db,
            "get_or_create_home_workspace",
            create_autospec(
                agent_tools.ws_db.get_or_create_home_workspace,
                spec_set=True,
                return_value={"workspace_id": home_ws_id, "user_id": "ext-user-1"},
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "_db_get_grant",
            create_autospec(agent_tools._db_get_grant, spec_set=True, return_value=None),
        )
        monkeypatch.setattr(
            agent_tools.conv_db,
            "create_thread",
            create_autospec(
                agent_tools.conv_db.create_thread,
                spec_set=True,
                side_effect=lambda **kw: {"conversation_thread_id": kw["conversation_thread_id"]},
            ),
        )

        stored_runs: dict[str, dict[str, Any]] = {}
        monkeypatch.setattr(
            agent_tools.tl_db,
            "find_run_by_request_key",
            create_autospec(
                agent_tools.tl_db.find_run_by_request_key,
                spec_set=True,
                side_effect=lambda rk: stored_runs.get(rk),
            ),
        )
        monkeypatch.setattr(
            agent_tools.conv_db,
            "get_thread_by_id",
            create_autospec(
                agent_tools.conv_db.get_thread_by_id,
                spec_set=True,
                side_effect=lambda tid: {
                    "conversation_thread_id": tid,
                    "workspace_id": home_ws_id,
                    "user_id": "ext-user-1",
                    "metadata": {"role": "chief_of_staff"},
                },
            ),
        )

        async def _slow_dispatch(**kw: Any) -> tuple[int, dict[str, Any]]:
            await asyncio.sleep(0.05)
            rid = str(uuid4())
            run_row = {
                "conversation_thread_id": kw["thread_id"],
                "conversation_response_id": rid,
                "user_id": kw["user_id"],
                "request_key": kw["request_key"],
            }
            active_runs.append(run_row)
            stored_runs[kw["request_key"]] = run_row
            return 200, {"thread_id": kw["thread_id"], "run_id": rid}

        monkeypatch.setattr(
            agent_tools,
            "_dispatch_thread_message_asgi",
            create_autospec(
                agent_tools._dispatch_thread_message_asgi,
                spec_set=True,
                side_effect=_slow_dispatch,
            ),
        )

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            res_a, res_b = await asyncio.gather(
                mcp_env["server"].call_tool(
                    "submit_research_task",
                    {"prompt": "任务 A", "idempotency_key": "conc-a"},
                ),
                mcp_env["server"].call_tool(
                    "submit_research_task",
                    {"prompt": "任务 B", "idempotency_key": "conc-b"},
                ),
            )
        finally:
            _unbind_principal(tokens)

        results = [res_a, res_b]
        ok_results = [r for r in results if not r.is_error]
        err_results = [r for r in results if r.is_error]
        assert len(ok_results) == 1
        assert len(err_results) == 1
        assert _decode_result(err_results[0])["error"] == "rate_limited"
        assert "dalton:mcp:task_lock:ext-user-1" not in mcp_env["redis"].store

    @pytest.mark.asyncio
    async def test_audit_never_logs_plaintext_prompt_query_path_or_section(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 4: prompt, search query, file path, and section only record length + hash."""
        ws_id = str(uuid4())
        pub_id = str(uuid4())
        secret_prompt = "CONFIDENTIAL_PROMPT_ALPHA"
        secret_path = "private_deal/model_v9.md"
        secret_query = "CONFIDENTIAL_SEARCH_TERM"
        secret_section = "CONFIDENTIAL_SECTION_HEADING"

        ws_guard = create_autospec(
            agent_tools.require_workspace_access,
            spec_set=True,
            return_value={"workspace_id": ws_id, "user_id": "ext-user-1"},
        )
        monkeypatch.setattr(agent_tools, "require_workspace_access", ws_guard)
        monkeypatch.setattr(
            agent_tools.workspace_files_crud,
            "list_workspace_files",
            create_autospec(
                agent_tools.workspace_files_crud.list_workspace_files,
                spec_set=True,
                return_value={"files": ["private_deal/model_v9.md"]},
            ),
        )
        monkeypatch.setattr(
            agent_tools.workspace_files_crud,
            "read_workspace_file",
            create_autospec(
                agent_tools.workspace_files_crud.read_workspace_file,
                spec_set=True,
                return_value={"path": secret_path, "content": "hello"},
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "_db_get_grant",
            create_autospec(agent_tools._db_get_grant, spec_set=True, return_value=None),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "find_run_by_request_key",
            create_autospec(
                agent_tools.tl_db.find_run_by_request_key, spec_set=True, return_value=None
            ),
        )
        monkeypatch.setattr(
            agent_tools.conv_db,
            "create_thread",
            create_autospec(
                agent_tools.conv_db.create_thread,
                spec_set=True,
                side_effect=lambda **kw: {"conversation_thread_id": kw["conversation_thread_id"]},
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "_dispatch_thread_message_asgi",
            create_autospec(
                agent_tools._dispatch_thread_message_asgi,
                spec_set=True,
                return_value=(200, {"run_id": str(uuid4())}),
            ),
        )
        monkeypatch.setattr(
            agent_tools.ws_db,
            "get_workspaces_for_user",
            create_autospec(
                agent_tools.ws_db.get_workspaces_for_user,
                spec_set=True,
                return_value=([], 0),
            ),
        )
        monkeypatch.setattr(
            agent_tools.verdict_db,
            "list_user_verdicts",
            create_autospec(
                agent_tools.verdict_db.list_user_verdicts, spec_set=True, return_value=[]
            ),
        )
        monkeypatch.setattr(
            agent_tools.monitor_service,
            "list_monitors_for_user",
            create_autospec(
                agent_tools.monitor_service.list_monitors_for_user,
                spec_set=True,
                return_value=[],
            ),
        )
        monkeypatch.setattr(
            agent_tools.shared_documents,
            "list_shared_documents_for_user",
            create_autospec(
                agent_tools.shared_documents.list_shared_documents_for_user,
                spec_set=True,
                return_value=[],
            ),
        )
        monkeypatch.setattr(
            agent_tools.pub_db,
            "get_publication",
            create_autospec(
                agent_tools.pub_db.get_publication,
                spec_set=True,
                return_value={
                    "publication_id": pub_id,
                    "workspace_id": ws_id,
                    "user_id": "ext-user-1",
                    "title": "Report",
                },
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "_get_publication_text",
            create_autospec(
                agent_tools._get_publication_text,
                spec_set=True,
                return_value=f"## {secret_section}\n\nBody text.",
            ),
        )

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            await mcp_env["server"].call_tool(
                "list_workspace_files", {"workspace_id": ws_id, "path": secret_path}
            )
            await mcp_env["server"].call_tool(
                "read_workspace_file", {"workspace_id": ws_id, "path": secret_path}
            )
            await mcp_env["server"].call_tool(
                "submit_research_task",
                {"workspace_id": ws_id, "prompt": secret_prompt},
            )
            await mcp_env["server"].call_tool(
                "list_reports_and_cards", {"query": secret_query}
            )
            await mcp_env["server"].call_tool(
                "read_report_or_card",
                {"item_id": f"pub:{pub_id}", "section": secret_section},
            )
            await guards.flush_audit_tasks()
        finally:
            _unbind_principal(tokens)

        dumped = json.dumps(mcp_env["audit_records"], ensure_ascii=False)
        for sensitive in (secret_prompt, secret_path, secret_query.lower(), secret_section):
            assert sensitive not in dumped

        by_tool = {r["tool_name"]: r["args_summary"] for r in mcp_env["audit_records"]}
        assert set(by_tool["submit_research_task"]["prompt_summary"].keys()) == {
            "chars",
            "bytes",
            "sha256",
        }
        assert set(by_tool["read_workspace_file"]["path_summary"].keys()) == {
            "chars",
            "bytes",
            "sha256",
        }
        assert set(by_tool["list_reports_and_cards"]["query_summary"].keys()) == {
            "chars",
            "bytes",
            "sha256",
        }
        assert set(by_tool["read_report_or_card"]["section_summary"].keys()) == {
            "chars",
            "bytes",
            "sha256",
        }

        # Guard-level defense-in-depth hashes even short sensitive keys directly.
        direct = guards.sanitize_args_summary(
            {"prompt": "hi", "query": "nvda", "path": "a.md", "section": "s1"}
        )
        for key in ("prompt", "query", "path", "section"):
            assert isinstance(direct[key], dict)
            assert set(direct[key].keys()) == {"chars", "bytes", "sha256"}

    @pytest.mark.asyncio
    async def test_mcp_file_tools_hide_and_block_agents_dir_virtual_and_symlinks(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 5: .agents/ (incl. virtual files & resolved symlinks) is blocked for ALL tiers."""
        ws_id = str(uuid4())
        # Even internal tier must never see or read .agents/.
        mcp_env["tier_mock"].return_value = "internal"
        ws_guard = create_autospec(
            agent_tools.require_workspace_access,
            spec_set=True,
            return_value={"workspace_id": ws_id, "user_id": "int-user-1"},
        )
        list_mock = create_autospec(
            agent_tools.workspace_files_crud.list_workspace_files,
            spec_set=True,
            return_value={
                "path": ".",
                "files": [
                    "reports/nvda.md",
                    ".agents/user/portfolio.json",
                    ".agents/automations/daily.json",
                    ".agents/threads/t1/commands/cmd1.log",
                    {"path": "sub/../.agents/hidden.txt", "type": "file"},
                ],
            },
        )
        read_mock = create_autospec(
            agent_tools.workspace_files_crud.read_workspace_file,
            spec_set=True,
            return_value={
                "workspace_id": ws_id,
                "path": ".agents/threads/t1/commands/cmd1.log",
                "content": "SUPER_SECRET_AGENT_LOG",
            },
        )
        monkeypatch.setattr(agent_tools, "require_workspace_access", ws_guard)
        monkeypatch.setattr(
            agent_tools.workspace_files_crud, "list_workspace_files", list_mock
        )
        monkeypatch.setattr(
            agent_tools.workspace_files_crud, "read_workspace_file", read_mock
        )

        tokens = _bind_principal(user_id="int-user-1")
        try:
            list_res = await mcp_env["server"].call_tool(
                "list_workspace_files",
                {"workspace_id": ws_id, "include_system": True},
            )
            list_agents_res = await mcp_env["server"].call_tool(
                "list_workspace_files",
                {"workspace_id": ws_id, "path": ".agents/user"},
            )
            read_virtual_res = await mcp_env["server"].call_tool(
                "read_workspace_file",
                {"workspace_id": ws_id, "path": ".agents/user/portfolio.json"},
            )
            read_traversal_res = await mcp_env["server"].call_tool(
                "read_workspace_file",
                {"workspace_id": ws_id, "path": "reports/../.agents/threads/a.log"},
            )
            # Symlink named innocuously whose resolved canonical path lands in .agents/.
            read_symlink_res = await mcp_env["server"].call_tool(
                "read_workspace_file",
                {"workspace_id": ws_id, "path": "reports/innocent_link.md"},
            )
        finally:
            _unbind_principal(tokens)

        assert list_res.is_error is False
        entries = _decode_result(list_res)["entries"]
        assert [e["path"] for e in entries] == ["reports/nvda.md"]
        # Always forced include_system=False on underlying CRUD call.
        assert list_mock.await_args.kwargs["include_system"] is False

        assert list_agents_res.is_error is True
        assert _decode_result(list_agents_res)["error"] == "not_found"

        assert read_virtual_res.is_error is True
        assert _decode_result(read_virtual_res)["error"] == "not_found"
        assert read_traversal_res.is_error is True
        assert _decode_result(read_traversal_res)["error"] == "not_found"

        assert read_symlink_res.is_error is True
        symlink_body = _decode_result(read_symlink_res)
        assert symlink_body["error"] == "not_found"
        assert "SUPER_SECRET_AGENT_LOG" not in json.dumps(symlink_body)
        # Underlying read was called only for the symlink (direct .agents/ paths stopped earlier).
        assert read_mock.await_count == 1

    @pytest.mark.asyncio
    async def test_submit_uses_authoritative_run_record_and_rolling_implicit_window(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 7: task_id/run_id follow DB run row; implicit dedup crosses 10m clock boundary."""
        home_ws_id = str(uuid4())
        real_tid = str(uuid4())
        real_rid = str(uuid4())
        wrong_tid = str(uuid4())
        wrong_rid = str(uuid4())

        monkeypatch.setattr(
            agent_tools.ws_db,
            "get_or_create_home_workspace",
            create_autospec(
                agent_tools.ws_db.get_or_create_home_workspace,
                spec_set=True,
                return_value={"workspace_id": home_ws_id, "user_id": "ext-user-1"},
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "_db_get_grant",
            create_autospec(agent_tools._db_get_grant, spec_set=True, return_value=None),
        )
        monkeypatch.setattr(
            agent_tools.conv_db,
            "create_thread",
            create_autospec(
                agent_tools.conv_db.create_thread,
                spec_set=True,
                side_effect=lambda **kw: {"conversation_thread_id": kw["conversation_thread_id"]},
            ),
        )

        dispatched_rks: list[str] = []

        async def _dispatch_returning_wrong_ids(**kw: Any) -> tuple[int, dict[str, Any]]:
            dispatched_rks.append(kw["request_key"])
            return 200, {"thread_id": wrong_tid, "run_id": wrong_rid}

        dispatch_mock = create_autospec(
            agent_tools._dispatch_thread_message_asgi,
            spec_set=True,
            side_effect=_dispatch_returning_wrong_ids,
        )
        monkeypatch.setattr(agent_tools, "_dispatch_thread_message_asgi", dispatch_mock)
        monkeypatch.setattr(
            agent_tools.tl_db,
            "find_run_by_request_key",
            create_autospec(
                agent_tools.tl_db.find_run_by_request_key,
                spec_set=True,
                side_effect=lambda rk: (
                    {
                        "conversation_thread_id": real_tid,
                        "conversation_response_id": real_rid,
                        "user_id": "ext-user-1",
                        "request_key": rk,
                    }
                    if rk in dispatched_rks
                    else None
                ),
            ),
        )
        monkeypatch.setattr(
            agent_tools.conv_db,
            "get_thread_by_id",
            create_autospec(
                agent_tools.conv_db.get_thread_by_id,
                spec_set=True,
                return_value={
                    "conversation_thread_id": real_tid,
                    "workspace_id": home_ws_id,
                    "user_id": "ext-user-1",
                    "metadata": {"role": "chief_of_staff"},
                },
            ),
        )

        # Simulate wall-clock crossing a fixed 10-minute boundary (599 -> 601).
        wall_clock = iter([599.0, 601.0])
        monkeypatch.setattr(agent_tools.time, "time", lambda: next(wall_clock, 601.0))

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            first_res = await mcp_env["server"].call_tool(
                "submit_research_task",
                {"prompt": "检查算力租赁回报率"},
            )
            second_res = await mcp_env["server"].call_tool(
                "submit_research_task",
                {"prompt": "检查算力租赁回报率"},
            )
        finally:
            _unbind_principal(tokens)

        assert first_res.is_error is False
        first_body = _decode_result(first_res)
        assert first_body["task_id"] == real_tid
        assert first_body["run_id"] == real_rid
        assert first_body["dalton_url"] == f"https://dalton.example.com/chat/{real_tid}"

        assert second_res.is_error is False
        second_body = _decode_result(second_res)
        assert second_body["deduplicated"] is True
        assert second_body["task_id"] == real_tid
        assert second_body["run_id"] == real_rid
        assert dispatch_mock.await_count == 1

    @pytest.mark.asyncio
    async def test_timeout_budget_covers_tier_lookup_and_rate_limit_prechecks(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 8: shared 28s deadline spans get_user_tier, rate limiting, and fn()."""
        monkeypatch.setattr(guards, "TOOL_TIMEOUT_SECONDS", 0.06)

        async def _slow_tier(_uid: str) -> str:
            await asyncio.sleep(0.04)
            return "external"

        mcp_env["tier_mock"].side_effect = _slow_tier

        async def _slow_fn() -> dict[str, Any]:
            await asyncio.sleep(0.04)
            return {"ok": True}

        # Combined 0.04 + 0.04 = 0.08 > 0.06 even though each individual step < 0.06.
        tokens = _bind_principal(user_id="ext-user-1")
        try:
            res = await guards.run_tool(
                "list_workspaces",
                scope="agent:read",
                kind="read",
                args_summary={},
                fn=_slow_fn,
            )
            await guards.flush_audit_tasks()
        finally:
            _unbind_principal(tokens)

        assert isinstance(res, CallToolResult) and res.is_error is True
        body = _decode_result(res)
        assert body["error"] == "timeout"
        assert body["retryable"] is True
        assert mcp_env["audit_records"][-1]["status"] == "timeout"

    @pytest.mark.asyncio
    async def test_read_workspace_file_413_and_missing_section_truncation(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 9: 413 returns file_too_large + download URL; missing section echo is truncated."""
        ws_id = str(uuid4())
        pub_id = str(uuid4())
        monkeypatch.setattr(
            agent_tools,
            "require_workspace_access",
            create_autospec(
                agent_tools.require_workspace_access,
                spec_set=True,
                return_value={"workspace_id": ws_id, "user_id": "ext-user-1"},
            ),
        )
        monkeypatch.setattr(
            agent_tools.workspace_files_crud,
            "read_workspace_file",
            create_autospec(
                agent_tools.workspace_files_crud.read_workspace_file,
                spec_set=True,
                side_effect=HTTPException(status_code=413, detail="Too large"),
            ),
        )
        monkeypatch.setattr(
            agent_tools.pub_db,
            "get_publication",
            create_autospec(
                agent_tools.pub_db.get_publication,
                spec_set=True,
                return_value={
                    "publication_id": pub_id,
                    "workspace_id": ws_id,
                    "user_id": "ext-user-1",
                    "title": "Report",
                },
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "_get_publication_text",
            create_autospec(
                agent_tools._get_publication_text,
                spec_set=True,
                return_value="## 执行摘要\n\n内容。",
            ),
        )

        huge_section = "超长不存在章节名" * 80
        tokens = _bind_principal(user_id="ext-user-1")
        try:
            large_res = await mcp_env["server"].call_tool(
                "read_workspace_file",
                {"workspace_id": ws_id, "path": "data/huge.csv"},
            )
            sec_res = await mcp_env["server"].call_tool(
                "read_report_or_card",
                {"item_id": f"pub:{pub_id}", "section": huge_section},
            )
        finally:
            _unbind_principal(tokens)

        assert large_res.is_error is True
        large_body = _decode_result(large_res)
        assert large_body["error"] == "file_too_large"
        assert large_body["retryable"] is False
        assert (
            f"https://dalton.example.com/chat/{ws_id}?file=data%2Fhuge.csv"
            in large_body["message"]
        )

        assert sec_res.is_error is True
        sec_body = _decode_result(sec_res)
        assert sec_body["error"] == "not_found"
        assert len(sec_body["message"]) < 200
        assert huge_section not in sec_body["message"]

    @pytest.mark.asyncio
    async def test_mcp_entrypoint_sets_caller_ip_from_trusted_proxy_in_audit(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 10: /mcp resolves caller_ip via extract_client_ip and records it in audit."""
        monkeypatch.setenv("DALTON_TRUSTED_PROXY_HOPS", "1")
        monkeypatch.setenv("DALTON_TRUSTED_PROXIES", "10.0.0.0/8")

        monkeypatch.setattr(
            mcp_server_mod,
            "has_capability",
            create_autospec(mcp_server_mod.has_capability, spec_set=True, return_value=True),
        )
        monkeypatch.setattr(
            mcp_server_mod,
            "is_company_system_user",
            create_autospec(
                mcp_server_mod.is_company_system_user, spec_set=True, return_value=False
            ),
        )
        monkeypatch.setattr(
            mcp_server_mod,
            "is_holder",
            create_autospec(mcp_server_mod.is_holder, spec_set=True, return_value=False),
        )
        monkeypatch.setattr(
            mcp_server_mod,
            "verify_mcp_access_token",
            create_autospec(
                mcp_server_mod.verify_mcp_access_token,
                spec_set=True,
                return_value=OAuthPrincipal(
                    user_id="ext-user-1",
                    client_id="https://client.example/mcp.json",
                    scopes=("agent:read",),
                    sid=str(uuid4()),
                    audience="https://dalton.example.com/mcp",
                ),
            ),
        )
        monkeypatch.setattr(
            agent_tools.portfolio_db,
            "get_user_portfolio",
            create_autospec(
                agent_tools.portfolio_db.get_user_portfolio,
                spec_set=True,
                return_value=[],
            ),
        )

        asgi_app = mcp_server_mod.McpGatewayASGIApp(server=mcp_env["server"])
        transport = httpx.ASGITransport(app=asgi_app, client=("10.2.3.4", 43210))
        async with httpx.AsyncClient(
            transport=transport, base_url="https://dalton.example.com"
        ) as client:
            resp = await client.post(
                "/mcp",
                headers={
                    "Authorization": "Bearer valid-test-token",
                    "Accept": "application/json, text/event-stream",
                    "X-Forwarded-For": "203.0.113.77",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "get_portfolio", "arguments": {}},
                },
            )
        await guards.flush_audit_tasks()

        assert resp.status_code == 200
        assert mcp_env["audit_records"]
        assert mcp_env["audit_records"][-1]["tool_name"] == "get_portfolio"
        assert mcp_env["audit_records"][-1]["caller_ip"] == "203.0.113.77"


# ---------------------------------------------------------------------------
# 8. Round-3 Review Fixes Coverage (Items 1–7)
# ---------------------------------------------------------------------------


class TestReviewRound3Fixes:
    @pytest.mark.asyncio
    async def test_run_automation_does_not_cache_empty_task_id_and_recovers_on_retry(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 1: empty conversation_thread_id returns starting without caching; retry recovers."""
        aid = str(uuid4())
        exec_id = str(uuid4())
        real_tid = str(uuid4())

        monkeypatch.setattr(
            agent_tools.auto_db,
            "get_automation",
            create_autospec(
                agent_tools.auto_db.get_automation,
                spec_set=True,
                return_value={
                    "automation_id": aid,
                    "user_id": "ext-user-1",
                    "scope": "personal",
                    "name": "Morning Brief",
                },
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "enforce_maintenance_admission_for_automation",
            create_autospec(
                agent_tools.enforce_maintenance_admission_for_automation,
                spec_set=True,
                return_value=None,
            ),
        )
        trigger_mock = create_autospec(
            agent_tools.automation_lifecycle.trigger_automation,
            spec_set=True,
            return_value={"execution_id": exec_id, "automation_id": aid, "status": "triggered"},
        )
        monkeypatch.setattr(
            agent_tools.automation_lifecycle, "trigger_automation", trigger_mock
        )

        exec_row_state: dict[str, Any] = {
            "automation_execution_id": exec_id,
            "automation_id": aid,
            "status": "pending",
            "conversation_thread_id": None,
        }
        exec_lookup_mock = create_autospec(
            agent_tools.exec_db.get_execution_for_settlement,
            spec_set=True,
            side_effect=lambda _eid: dict(exec_row_state),
        )
        monkeypatch.setattr(
            agent_tools.exec_db, "get_execution_for_settlement", exec_lookup_mock
        )

        idem_key = agent_tools._compute_request_key(
            user_id="ext-user-1",
            tool_name="run_automation",
            idempotency_key="auto-starting-1",
            implicit_parts=(aid,),
        )

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            # 1st call: execution has no conversation_thread_id yet -> status=starting, NOT cached.
            r1 = await mcp_env["server"].call_tool(
                "run_automation",
                {"automation_id": aid, "idempotency_key": "auto-starting-1"},
            )
            assert r1.is_error is False
            b1 = _decode_result(r1)
            assert b1["execution_id"] == exec_id
            assert b1["status"] == "starting"
            assert b1["task_id"] is None
            assert b1["thread_id"] is None
            assert b1["deduplicated"] is False
            assert f"dalton:mcp:idem:{idem_key}" not in mcp_env["redis"].store
            assert mcp_env["redis"].store.get(f"dalton:mcp:idem_exec:{idem_key}") == exec_id

            # 2nd call before thread appears: re-reads by execution_id, does not re-trigger or cache.
            r2 = await mcp_env["server"].call_tool(
                "run_automation",
                {"automation_id": aid, "idempotency_key": "auto-starting-1"},
            )
            assert r2.is_error is False
            b2 = _decode_result(r2)
            assert b2["execution_id"] == exec_id
            assert b2["status"] == "starting"
            assert b2["task_id"] is None
            assert b2["deduplicated"] is True
            assert f"dalton:mcp:idem:{idem_key}" not in mcp_env["redis"].store

            # Thread is now associated on the execution row.
            exec_row_state["status"] = "running"
            exec_row_state["conversation_thread_id"] = real_tid

            # 3rd call: re-reads by execution_id, sees thread_id, caches completed receipt.
            r3 = await mcp_env["server"].call_tool(
                "run_automation",
                {"automation_id": aid, "idempotency_key": "auto-starting-1"},
            )
            assert r3.is_error is False
            b3 = _decode_result(r3)
            assert b3["execution_id"] == exec_id
            assert b3["status"] == "running"
            assert b3["task_id"] == real_tid
            assert b3["thread_id"] == real_tid
            assert b3["deduplicated"] is True
            assert b3["dalton_url"] == f"https://dalton.example.com/chat/{real_tid}"
            assert f"dalton:mcp:idem:{idem_key}" in mcp_env["redis"].store

            # 4th call: hits idempotency cache directly without another DB lookup or trigger.
            r4 = await mcp_env["server"].call_tool(
                "run_automation",
                {"automation_id": aid, "idempotency_key": "auto-starting-1"},
            )
            assert r4.is_error is False
            b4 = _decode_result(r4)
            assert b4["task_id"] == real_tid
            assert b4["status"] == "running"
            assert b4["deduplicated"] is True
        finally:
            _unbind_principal(tokens)

        trigger_mock.assert_awaited_once_with(aid, "ext-user-1")
        assert exec_lookup_mock.await_count == 3
        quota_total = sum(
            int(v) for k, v in mcp_env["redis"].store.items() if ":quota:task:" in k
        )
        assert quota_total == 1

    @pytest.mark.asyncio
    async def test_workspace_file_deep_link_format_on_413_415_and_success(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 2: file links use build_workspace_file_deep_link (/chat/{ws_id}?file=<quoted>)."""
        ws_id = str(uuid4())
        file_path = "reports/Q4 2026/big model.xlsx"
        expected_url = f"https://dalton.example.com/chat/{ws_id}?file=reports%2FQ4%202026%2Fbig%20model.xlsx"

        monkeypatch.setattr(
            agent_tools,
            "require_workspace_access",
            create_autospec(
                agent_tools.require_workspace_access,
                spec_set=True,
                return_value={"workspace_id": ws_id, "user_id": "ext-user-1"},
            ),
        )
        read_mock = create_autospec(
            agent_tools.workspace_files_crud.read_workspace_file,
            spec_set=True,
            side_effect=[
                HTTPException(status_code=413, detail="Too large"),
                HTTPException(status_code=415, detail="Binary"),
                {"workspace_id": ws_id, "path": file_path, "content": "ok"},
            ],
        )
        monkeypatch.setattr(
            agent_tools.workspace_files_crud, "read_workspace_file", read_mock
        )

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            r413 = await mcp_env["server"].call_tool(
                "read_workspace_file", {"workspace_id": ws_id, "path": file_path}
            )
            r415 = await mcp_env["server"].call_tool(
                "read_workspace_file", {"workspace_id": ws_id, "path": file_path}
            )
            rok = await mcp_env["server"].call_tool(
                "read_workspace_file", {"workspace_id": ws_id, "path": file_path}
            )
        finally:
            _unbind_principal(tokens)

        assert r413.is_error is True
        assert expected_url in _decode_result(r413)["message"]
        assert r415.is_error is True
        assert expected_url in _decode_result(r415)["message"]
        assert rok.is_error is False
        assert _decode_result(rok)["dalton_url"] == expected_url

    @pytest.mark.asyncio
    async def test_task_lock_wait_propagates_timeout_error_without_swallowing(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 3: TimeoutError while waiting for task lock propagates to run_tool as timeout."""
        monkeypatch.setattr(guards, "TOOL_TIMEOUT_SECONDS", 0.05)
        monkeypatch.setattr(guards, "_TASK_LOCK_POLL_SECONDS", 0.01)

        # Case A: lock already held -> polling times out under run_tool budget.
        mcp_env["redis"].store["dalton:mcp:task_lock:ext-user-1"] = "lock:other"
        fn_mock = create_autospec(
            guards.flush_audit_tasks, spec_set=True, return_value={"ok": True}
        )
        tokens = _bind_principal(user_id="ext-user-1")
        try:
            res_poll = await guards.run_tool(
                "submit_research_task",
                scope="agent:run",
                kind="task",
                args_summary={},
                fn=fn_mock,
            )
            await guards.flush_audit_tasks()
        finally:
            _unbind_principal(tokens)
        mcp_env["redis"].store.pop("dalton:mcp:task_lock:ext-user-1", None)

        assert isinstance(res_poll, CallToolResult) and res_poll.is_error is True
        assert _decode_result(res_poll)["error"] == "timeout"
        assert mcp_env["audit_records"][-1]["status"] == "timeout"
        fn_mock.assert_not_awaited()

        # Case B: redis.set raises TimeoutError directly -> neither external nor internal swallows it.
        timeout_redis = create_autospec(_FakeRedisClient, instance=True, spec_set=True)
        timeout_redis.incr.return_value = 1
        timeout_redis.expire.return_value = True
        timeout_redis.set.side_effect = TimeoutError("lock wait timed out")
        timeout_cache = _FakeCacheWrapper(timeout_redis, enabled=True)
        monkeypatch.setattr(guards, "get_cache_client", lambda: timeout_cache)

        for tier in ("external", "internal"):
            mcp_env["tier_mock"].return_value = tier
            tokens = _bind_principal(user_id=f"{tier}-user-lock")
            try:
                res_err = await guards.run_tool(
                    "submit_research_task",
                    scope="agent:run",
                    kind="task",
                    args_summary={},
                    fn=fn_mock,
                )
            finally:
                _unbind_principal(tokens)
            assert isinstance(res_err, CallToolResult) and res_err.is_error is True
            assert _decode_result(res_err)["error"] == "timeout"
            fn_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_post_dispatch_timeout_preserves_idem_lock_and_recovers_after_expiry(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 4: timeout after dispatch preserves idem lock; retries wait then recover via DB/execution_id."""
        home_ws_id = str(uuid4())
        monkeypatch.setattr(agent_tools, "_IDEM_WAIT_SECONDS", 0.02)
        monkeypatch.setattr(agent_tools, "_IDEM_POLL_INTERVAL_SECONDS", 0.01)

        monkeypatch.setattr(
            agent_tools.ws_db,
            "get_or_create_home_workspace",
            create_autospec(
                agent_tools.ws_db.get_or_create_home_workspace,
                spec_set=True,
                return_value={"workspace_id": home_ws_id, "user_id": "ext-user-1"},
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "_db_get_grant",
            create_autospec(agent_tools._db_get_grant, spec_set=True, return_value=None),
        )
        monkeypatch.setattr(
            agent_tools.conv_db,
            "create_thread",
            create_autospec(
                agent_tools.conv_db.create_thread,
                spec_set=True,
                side_effect=lambda **kw: {"conversation_thread_id": kw["conversation_thread_id"]},
            ),
        )

        # --- Part A: submit_research_task explicit idempotency_key ---
        stored_runs: dict[str, dict[str, Any]] = {}
        first_dispatched_tid: list[str] = []

        async def _dispatch_and_record(**kw: Any) -> tuple[int, dict[str, Any]]:
            rid = str(uuid4())
            first_dispatched_tid.append(kw["thread_id"])
            stored_runs[kw["request_key"]] = {
                "conversation_thread_id": kw["thread_id"],
                "conversation_response_id": rid,
                "user_id": kw["user_id"],
                "request_key": kw["request_key"],
            }
            # Simulate timeout after dispatch was already received by backend.
            await asyncio.sleep(0.2)
            return 200, {"thread_id": kw["thread_id"], "run_id": rid}

        dispatch_mock = create_autospec(
            agent_tools._dispatch_thread_message_asgi,
            spec_set=True,
            side_effect=_dispatch_and_record,
        )
        monkeypatch.setattr(agent_tools, "_dispatch_thread_message_asgi", dispatch_mock)
        monkeypatch.setattr(
            agent_tools.tl_db,
            "find_run_by_request_key",
            create_autospec(
                agent_tools.tl_db.find_run_by_request_key,
                spec_set=True,
                side_effect=lambda rk: stored_runs.get(rk),
            ),
        )
        monkeypatch.setattr(
            agent_tools.conv_db,
            "get_thread_by_id",
            create_autospec(
                agent_tools.conv_db.get_thread_by_id,
                spec_set=True,
                side_effect=lambda tid: {
                    "conversation_thread_id": tid,
                    "workspace_id": home_ws_id,
                    "user_id": "ext-user-1",
                    "metadata": {"role": "chief_of_staff"},
                },
            ),
        )

        rk_explicit = agent_tools._compute_request_key(
            user_id="ext-user-1",
            tool_name="submit_research_task",
            idempotency_key="timeout-submit-1",
            implicit_parts=(),
        )
        rk_implicit = agent_tools._compute_request_key(
            user_id="ext-user-1",
            tool_name="submit_research_task",
            idempotency_key=None,
            implicit_parts=(home_ws_id, "", "隐式去重超时测试"),
        )

        monkeypatch.setattr(guards, "TOOL_TIMEOUT_SECONDS", 0.05)
        tokens = _bind_principal(user_id="ext-user-1")
        try:
            t1 = await mcp_env["server"].call_tool(
                "submit_research_task",
                {"prompt": "超时测试研究任务", "idempotency_key": "timeout-submit-1"},
            )
            assert t1.is_error is True
            assert _decode_result(t1)["error"] == "timeout"
            # Idempotency lock MUST still be held as pending: (not released).
            assert str(mcp_env["redis"].store.get(f"dalton:mcp:idem:{rk_explicit}", "")).startswith(
                "pending:"
            )

            # Retry while lock is held -> retryable conflict, no duplicate dispatch.
            monkeypatch.setattr(guards, "TOOL_TIMEOUT_SECONDS", 5.0)
            t2 = await mcp_env["server"].call_tool(
                "submit_research_task",
                {"prompt": "超时测试研究任务", "idempotency_key": "timeout-submit-1"},
            )
            assert t2.is_error is True
            t2_body = _decode_result(t2)
            assert t2_body["error"] == "conflict"
            assert t2_body["retryable"] is True
            assert dispatch_mock.await_count == 1

            # Simulate lock TTL expiry -> retry finds existing run by request_key.
            del mcp_env["redis"].store[f"dalton:mcp:idem:{rk_explicit}"]
            t3 = await mcp_env["server"].call_tool(
                "submit_research_task",
                {"prompt": "超时测试研究任务", "idempotency_key": "timeout-submit-1"},
            )
            assert t3.is_error is False
            t3_body = _decode_result(t3)
            assert t3_body["task_id"] == first_dispatched_tid[0]
            assert t3_body["deduplicated"] is True
            assert dispatch_mock.await_count == 1

            # --- Part B: submit_research_task implicit key (no idempotency_key) ---
            monkeypatch.setattr(guards, "TOOL_TIMEOUT_SECONDS", 0.05)
            i1 = await mcp_env["server"].call_tool(
                "submit_research_task",
                {"prompt": "隐式去重超时测试"},
            )
            assert i1.is_error is True
            assert _decode_result(i1)["error"] == "timeout"
            assert str(mcp_env["redis"].store.get(f"dalton:mcp:idem:{rk_implicit}", "")).startswith(
                "pending:"
            )

            monkeypatch.setattr(guards, "TOOL_TIMEOUT_SECONDS", 5.0)
            i2 = await mcp_env["server"].call_tool(
                "submit_research_task",
                {"prompt": "隐式去重超时测试"},
            )
            assert i2.is_error is True
            assert _decode_result(i2)["error"] == "conflict"
            assert _decode_result(i2)["retryable"] is True
            assert dispatch_mock.await_count == 2

            # --- Part C: run_automation timeout after trigger_automation ---
            aid = str(uuid4())
            exec_id = str(uuid4())
            auto_tid = str(uuid4())
            rk_auto = agent_tools._compute_request_key(
                user_id="ext-user-1",
                tool_name="run_automation",
                idempotency_key="timeout-auto-1",
                implicit_parts=(aid,),
            )
            monkeypatch.setattr(
                agent_tools.auto_db,
                "get_automation",
                create_autospec(
                    agent_tools.auto_db.get_automation,
                    spec_set=True,
                    return_value={
                        "automation_id": aid,
                        "user_id": "ext-user-1",
                        "scope": "personal",
                    },
                ),
            )
            monkeypatch.setattr(
                agent_tools,
                "enforce_maintenance_admission_for_automation",
                create_autospec(
                    agent_tools.enforce_maintenance_admission_for_automation,
                    spec_set=True,
                    return_value=None,
                ),
            )
            trigger_mock = create_autospec(
                agent_tools.automation_lifecycle.trigger_automation,
                spec_set=True,
                return_value={"execution_id": exec_id, "automation_id": aid, "status": "triggered"},
            )
            monkeypatch.setattr(
                agent_tools.automation_lifecycle, "trigger_automation", trigger_mock
            )

            slow_once = {"done": False}

            async def _slow_then_ready_exec(_eid: str) -> dict[str, Any]:
                if not slow_once["done"]:
                    slow_once["done"] = True
                    await asyncio.sleep(0.2)
                return {
                    "automation_execution_id": exec_id,
                    "automation_id": aid,
                    "status": "running",
                    "conversation_thread_id": auto_tid,
                }

            monkeypatch.setattr(
                agent_tools.exec_db,
                "get_execution_for_settlement",
                create_autospec(
                    agent_tools.exec_db.get_execution_for_settlement,
                    spec_set=True,
                    side_effect=_slow_then_ready_exec,
                ),
            )

            monkeypatch.setattr(guards, "TOOL_TIMEOUT_SECONDS", 0.05)
            a1 = await mcp_env["server"].call_tool(
                "run_automation",
                {"automation_id": aid, "idempotency_key": "timeout-auto-1"},
            )
            assert a1.is_error is True
            assert _decode_result(a1)["error"] == "timeout"
            assert str(mcp_env["redis"].store.get(f"dalton:mcp:idem:{rk_auto}", "")).startswith(
                "pending:"
            )

            # Retry while lock is held -> retryable conflict, no duplicate trigger.
            monkeypatch.setattr(guards, "TOOL_TIMEOUT_SECONDS", 5.0)
            a2 = await mcp_env["server"].call_tool(
                "run_automation",
                {"automation_id": aid, "idempotency_key": "timeout-auto-1"},
            )
            assert a2.is_error is True
            assert _decode_result(a2)["error"] == "conflict"
            assert _decode_result(a2)["retryable"] is True
            assert trigger_mock.await_count == 1

            # Simulate lock TTL expiry -> retry recovers existing execution by execution_id.
            del mcp_env["redis"].store[f"dalton:mcp:idem:{rk_auto}"]
            a3 = await mcp_env["server"].call_tool(
                "run_automation",
                {"automation_id": aid, "idempotency_key": "timeout-auto-1"},
            )
            assert a3.is_error is False
            a3_body = _decode_result(a3)
            assert a3_body["execution_id"] == exec_id
            assert a3_body["task_id"] == auto_tid
            assert a3_body["deduplicated"] is True
            assert trigger_mock.await_count == 1
        finally:
            _unbind_principal(tokens)

    @pytest.mark.asyncio
    async def test_concurrency_cap_counts_unlinked_automation_executions_without_double_counting(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 5: pending/running automation executions count toward cap without double-counting."""
        # The counting rules are what this pins; fix the cap at 2 to keep the cases small.
        monkeypatch.setitem(guards._TASK_MAX_CONCURRENT, "external", 2)
        # Case 1: 0 open runs + 2 pending/running automation executions -> hits external cap (2).
        mcp_env["open_runs_mock"].return_value = []
        mcp_env["open_execs_mock"].return_value = [
            {
                "automation_execution_id": str(uuid4()),
                "status": "pending",
                "conversation_response_id": None,
                "conversation_thread_id": None,
            },
            {
                "automation_execution_id": str(uuid4()),
                "status": "running",
                "conversation_response_id": None,
                "conversation_thread_id": None,
            },
        ]
        with pytest.raises(guards.McpToolError) as exc_info:
            await guards._check_task_concurrency(user_id="ext-user-1", user_tier="external")
        assert exc_info.value.error == "rate_limited"

        # Case 2: 1 open run + 1 unlinked pending automation execution -> hits cap (2).
        run1_id = str(uuid4())
        tid1 = str(uuid4())
        mcp_env["open_runs_mock"].return_value = [
            {"conversation_response_id": run1_id, "conversation_thread_id": tid1}
        ]
        mcp_env["open_execs_mock"].return_value = [
            {
                "automation_execution_id": str(uuid4()),
                "status": "pending",
                "conversation_response_id": None,
                "conversation_thread_id": None,
            }
        ]
        with pytest.raises(guards.McpToolError) as exc_info2:
            await guards._check_task_concurrency(user_id="ext-user-1", user_tier="external")
        assert exc_info2.value.error == "rate_limited"

        # Case 3: 1 open run + 1 running execution for that SAME run (by response_id or thread_id)
        # must NOT double-count (total active = 1 < 2 -> allowed).
        mcp_env["open_execs_mock"].return_value = [
            {
                "automation_execution_id": str(uuid4()),
                "status": "running",
                "conversation_response_id": run1_id,
                "conversation_thread_id": tid1,
            },
            {
                "automation_execution_id": str(uuid4()),
                "status": "running",
                "conversation_response_id": None,
                "conversation_thread_id": tid1,
            },
        ]
        await guards._check_task_concurrency(user_id="ext-user-1", user_tier="external")

    @pytest.mark.asyncio
    async def test_list_reports_and_cards_hashes_ticker_in_audit(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 6: list_reports_and_cards records ticker as length+hash only in audit."""
        secret_ticker = "CONFIDENTIAL_TICKER_99"
        monkeypatch.setattr(
            agent_tools.ws_db,
            "get_workspaces_for_user",
            create_autospec(
                agent_tools.ws_db.get_workspaces_for_user,
                spec_set=True,
                return_value=([], 0),
            ),
        )
        monkeypatch.setattr(
            agent_tools.verdict_db,
            "list_user_verdicts",
            create_autospec(
                agent_tools.verdict_db.list_user_verdicts, spec_set=True, return_value=[]
            ),
        )
        monkeypatch.setattr(
            agent_tools.monitor_service,
            "list_monitors_for_user",
            create_autospec(
                agent_tools.monitor_service.list_monitors_for_user,
                spec_set=True,
                return_value=[],
            ),
        )
        monkeypatch.setattr(
            agent_tools.shared_documents,
            "list_shared_documents_for_user",
            create_autospec(
                agent_tools.shared_documents.list_shared_documents_for_user,
                spec_set=True,
                return_value=[],
            ),
        )

        tokens = _bind_principal(user_id="ext-user-1")
        try:
            res = await mcp_env["server"].call_tool(
                "list_reports_and_cards",
                {"ticker": secret_ticker, "query": "earnings"},
            )
            await guards.flush_audit_tasks()
        finally:
            _unbind_principal(tokens)

        assert res.is_error is False
        dumped = json.dumps(mcp_env["audit_records"], ensure_ascii=False)
        assert secret_ticker not in dumped
        assert secret_ticker.lower() not in dumped
        args_summary = mcp_env["audit_records"][-1]["args_summary"]
        assert "ticker" not in args_summary
        assert set(args_summary["ticker_summary"].keys()) == {"chars", "bytes", "sha256"}

    @pytest.mark.asyncio
    async def test_workspace_file_tools_hide_and_block_symlinks_to_agents_before_listing_or_open(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Item 7: symlinks resolving to .agents/ are hidden from listing and rejected before open."""
        ws_id = str(uuid4())
        work_dir = f"/home/workspace/{ws_id}"
        ws_row = {"workspace_id": ws_id, "user_id": "int-user-1", "status": "running"}

        class _SandboxStub:
            def is_ready(self) -> bool:
                return True

        fake_sandbox = create_autospec(_SandboxStub, instance=True, spec_set=True)
        fake_sandbox.is_ready.return_value = True
        mcp_env["sandbox_if_running_mock"].return_value = fake_sandbox

        symlink_targets: dict[str, str | None] = {
            f"{work_dir}/reports/clean.md": f"{work_dir}/reports/clean.md",
            f"{work_dir}/reports/link_to_agents_log.md": f"{work_dir}/.agents/threads/t1/commands/c1.log",
            f"{work_dir}/reports/link_to_shared_agents.md": "/home/workspace/.agents/tools/docs/sec.md",
            f"{work_dir}/reports/escaped_link.md": None,
            f"{work_dir}/reports/link_to_agents_dir": f"{work_dir}/.agents/threads",
            f"{work_dir}/reports/link_to_agents_bin.pdf": f"{work_dir}/.agents/threads/t1/secret.pdf",
        }

        monkeypatch.setattr(
            agent_tools,
            "owner_work_dir",
            create_autospec(
                agent_tools.owner_work_dir, spec_set=True, return_value=work_dir
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "previous_dir_names_of",
            create_autospec(
                agent_tools.previous_dir_names_of, spec_set=True, return_value=()
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "contained_sandbox_paths",
            create_autospec(
                agent_tools.contained_sandbox_paths,
                spec_set=True,
                side_effect=lambda _sb, abs_paths, *, work_dir, strict=False: [
                    symlink_targets.get(p, p) for p in abs_paths
                ],
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "to_client_path",
            create_autospec(
                agent_tools.to_client_path,
                spec_set=True,
                side_effect=lambda _sb, canonical, wd: (
                    canonical[len(wd) + 1 :] if canonical.startswith(f"{wd}/") else canonical
                ),
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "require_workspace_access",
            create_autospec(
                agent_tools.require_workspace_access,
                spec_set=True,
                return_value=ws_row,
            ),
        )
        list_mock = create_autospec(
            agent_tools.workspace_files_crud.list_workspace_files,
            spec_set=True,
            return_value={
                "path": ".",
                "sandbox_ready": True,
                "files": [
                    "reports/clean.md",
                    "reports/link_to_agents_log.md",
                    "reports/link_to_shared_agents.md",
                    "reports/escaped_link.md",
                ],
            },
        )
        read_mock = create_autospec(
            agent_tools.workspace_files_crud.read_workspace_file,
            spec_set=True,
            side_effect=HTTPException(status_code=415, detail="Binary"),
        )
        monkeypatch.setattr(
            agent_tools.workspace_files_crud, "list_workspace_files", list_mock
        )
        monkeypatch.setattr(
            agent_tools.workspace_files_crud, "read_workspace_file", read_mock
        )

        tokens = _bind_principal(user_id="int-user-1")
        try:
            # 1. Listing directory symlink pointing to .agents/ -> not_found before listing.
            dir_res = await mcp_env["server"].call_tool(
                "list_workspace_files",
                {"workspace_id": ws_id, "path": "reports/link_to_agents_dir"},
            )
            # 2. Listing workspace root hides all symlinks resolving into .agents/ or escaping.
            root_res = await mcp_env["server"].call_tool(
                "list_workspace_files",
                {"workspace_id": ws_id},
            )
            # 3. Opening symlink to binary file in .agents/ -> not_found BEFORE crud.read is called.
            read_res = await mcp_env["server"].call_tool(
                "read_workspace_file",
                {"workspace_id": ws_id, "path": "reports/link_to_agents_bin.pdf"},
            )
        finally:
            _unbind_principal(tokens)

        assert dir_res.is_error is True
        assert _decode_result(dir_res)["error"] == "not_found"
        # list_workspace_files CRUD called only for root_res, never for symlinked dir.
        list_mock.assert_awaited_once()

        assert root_res.is_error is False
        entries = _decode_result(root_res)["entries"]
        assert [e["path"] for e in entries] == ["reports/clean.md"]

        assert read_res.is_error is True
        assert _decode_result(read_res)["error"] == "not_found"
        read_mock.assert_not_called()


class TestLane266AgentHardening:
    """Targeted regression tests for retained lane 266 receipt & lock-release fixes."""

    @pytest.mark.asyncio
    async def test_expired_receipt_uses_existing_thread_workspace_and_role_and_fails_retryably_on_read_error(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from src.server.database.home_workspace import get_home_workspace_id

        user_id = "ext-user-1"
        ws_a = str(uuid4())
        ws_b = str(uuid4())
        user_home_ws_id = get_home_workspace_id(user_id)
        existing_tid = str(uuid4())
        existing_rid = str(uuid4())

        async def _ws_access(
            workspace_id: str,
            uid: str,
            *,
            channel: str = "web",
            need: str = "read",
            workspace: Any = None,
        ) -> dict[str, Any]:
            return {
                "workspace_id": workspace_id,
                "user_id": uid,
                "is_home": False,
                "status": "running",
            }

        monkeypatch.setattr(
            agent_tools,
            "require_workspace_access",
            create_autospec(
                agent_tools.require_workspace_access,
                spec_set=True,
                side_effect=_ws_access,
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "find_run_by_request_key",
            create_autospec(
                agent_tools.tl_db.find_run_by_request_key,
                spec_set=True,
                return_value={
                    "conversation_thread_id": existing_tid,
                    "conversation_response_id": existing_rid,
                    "user_id": user_id,
                },
            ),
        )
        create_thread_mock = create_autospec(agent_tools.conv_db.create_thread, spec_set=True)
        monkeypatch.setattr(agent_tools.conv_db, "create_thread", create_thread_mock)

        # 1) DB read failure -> retryable service_unavailable, never returns ws_b, never writes Redis.
        get_thread_mock = create_autospec(
            agent_tools.conv_db.get_thread_by_id,
            spec_set=True,
            side_effect=RuntimeError("db read failed"),
        )
        monkeypatch.setattr(agent_tools.conv_db, "get_thread_by_id", get_thread_mock)

        tokens = _bind_principal(user_id=user_id, scopes=("agent:run",))
        try:
            err_res = await mcp_env["server"].call_tool(
                "submit_research_task",
                {
                    "prompt": "Compare NVDA vs AMD",
                    "workspace_id": ws_b,
                    "idempotency_key": "retry-after-expiry-key",
                },
            )
        finally:
            _unbind_principal(tokens)

        assert err_res.is_error is True
        err_body = _decode_result(err_res)
        assert err_body["error"] == "service_unavailable"
        assert err_body["retryable"] is True
        assert not any(k.startswith("dalton:mcp:idem:") for k in mcp_env["redis"].store)
        create_thread_mock.assert_not_called()

        # 2) Thread has no metadata['role'] and sits in user's Home workspace:
        #    verifies is_home_id(user_id, resolved_ws_id) parameter order -> role='chief_of_staff'.
        get_thread_mock.side_effect = None
        get_thread_mock.return_value = {
            "conversation_thread_id": existing_tid,
            "workspace_id": user_home_ws_id,
            "user_id": user_id,
            "metadata": {},
        }
        tokens = _bind_principal(user_id=user_id, scopes=("agent:run",))
        try:
            home_res = await mcp_env["server"].call_tool(
                "submit_research_task",
                {
                    "prompt": "Compare NVDA vs AMD",
                    "workspace_id": ws_b,
                    "idempotency_key": "retry-after-expiry-key",
                },
            )
        finally:
            _unbind_principal(tokens)

        assert home_res.is_error is False
        home_body = _decode_result(home_res)
        assert home_body["deduplicated"] is True
        assert home_body["workspace_id"] == user_home_ws_id
        assert home_body["role"] == "chief_of_staff"

        # 3) Expired receipt retried on ws_b when existing thread lives in ws_a -> returns ws_a & analyst.
        mcp_env["redis"].store.clear()
        get_thread_mock.return_value = {
            "conversation_thread_id": existing_tid,
            "workspace_id": ws_a,
            "user_id": user_id,
            "metadata": {},
        }
        tokens = _bind_principal(user_id=user_id, scopes=("agent:run",))
        try:
            ws_res = await mcp_env["server"].call_tool(
                "submit_research_task",
                {
                    "prompt": "Compare NVDA vs AMD",
                    "workspace_id": ws_b,
                    "idempotency_key": "retry-after-expiry-key",
                },
            )
        finally:
            _unbind_principal(tokens)

        assert ws_res.is_error is False
        ws_body = _decode_result(ws_res)
        assert ws_body["workspace_id"] == ws_a
        assert ws_body["role"] == "analyst"
        idem_entries = [
            json.loads(v)
            for k, v in mcp_env["redis"].store.items()
            if k.startswith("dalton:mcp:idem:")
        ]
        assert len(idem_entries) == 1
        assert idem_entries[0]["workspace_id"] == ws_a

    @pytest.mark.asyncio
    async def test_lock_release_uses_redis_cache_atomic_release_lock_with_independent_short_deadline(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from src.utils.cache.redis_cache import RedisCacheClient

        monkeypatch.setattr(guards, "_LOCK_RELEASE_TIMEOUT_SECONDS", 0.08)

        raw_client = _FakeRedisClient()
        cache_double = create_autospec(RedisCacheClient, instance=True)
        cache_double.enabled = True
        cache_double.client = raw_client

        async def _hang_release(key: str, token: str) -> None:
            await asyncio.sleep(5.0)

        cache_double.release_lock.side_effect = _hang_release
        monkeypatch.setattr(
            agent_tools,
            "get_cache_client",
            create_autospec(agent_tools.get_cache_client, return_value=cache_double),
        )

        t0 = asyncio.get_running_loop().time()
        await agent_tools._idem_release("rk-hanging", "tok-1")
        elapsed = asyncio.get_running_loop().time() - t0

        cache_double.release_lock.assert_awaited_once_with("dalton:mcp:idem:rk-hanging", "tok-1")
        assert 0.06 <= elapsed < 0.5

        # Also verify task_dispatch_admission delegates lock release to RedisCacheClient.release_lock.
        cache_double.release_lock.reset_mock()
        cache_double.release_lock.side_effect = None
        cache_double.release_lock.return_value = None
        monkeypatch.setattr(
            guards,
            "get_cache_client",
            create_autospec(guards.get_cache_client, return_value=cache_double),
        )
        monkeypatch.setattr(
            guards,
            "_check_task_concurrency",
            create_autospec(guards._check_task_concurrency, return_value=None),
        )
        async with guards.task_dispatch_admission(user_id="ext-user-1", user_tier="external"):
            pass
        cache_double.release_lock.assert_awaited_once()
        assert cache_double.release_lock.await_args.args[0] == "dalton:mcp:task_lock:ext-user-1"

        # A cancelled caller returns at once; the shielded release keeps running and still finishes.
        released = asyncio.Event()

        async def _short_cleanup() -> None:
            await asyncio.sleep(0.05)
            released.set()

        runner = asyncio.create_task(guards._release_with_deadline(_short_cleanup(), timeout_s=2.0))
        await asyncio.sleep(0.01)
        runner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await runner
        await asyncio.wait_for(released.wait(), timeout=1.0)

        # Without release_lock or eval, _release_redis_lock skips cleanup instead of non-atomic GET+DELETE.
        class _GetDelOnlyRedis:
            async def get(self, key: str) -> Any:
                return "tok-1"

            async def delete(self, key: str) -> int:
                return 1

        no_atomic_client = create_autospec(_GetDelOnlyRedis, instance=True, spec_set=True)
        await guards._release_redis_lock(no_atomic_client, "dalton:mcp:idem:k", "tok-1")
        no_atomic_client.get.assert_not_called()
        no_atomic_client.delete.assert_not_called()

    @pytest.mark.asyncio
    async def test_submit_research_task_uses_turn_route_for_home_workspace_role(
        self,
        mcp_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from src.server.database.home_workspace import get_home_workspace_id

        user_id = "ext-user-1"
        user_home_ws_id = get_home_workspace_id(user_id)
        home_row = {
            "workspace_id": user_home_ws_id,
            "user_id": user_id,
            "status": "home",
            "config": {"is_home": True},
        }
        monkeypatch.setattr(
            agent_tools,
            "require_workspace_access",
            create_autospec(
                agent_tools.require_workspace_access, spec_set=True, return_value=home_row
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "_db_get_grant",
            create_autospec(agent_tools._db_get_grant, spec_set=True, return_value=None),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "find_run_by_request_key",
            create_autospec(
                agent_tools.tl_db.find_run_by_request_key, spec_set=True, return_value=None
            ),
        )
        created_meta: list[dict[str, Any]] = []

        async def _capture_create(**kwargs: Any) -> dict[str, Any]:
            created_meta.append(dict(kwargs.get("metadata") or {}))
            return {"conversation_thread_id": kwargs["conversation_thread_id"]}

        monkeypatch.setattr(
            agent_tools.conv_db,
            "create_thread",
            create_autospec(
                agent_tools.conv_db.create_thread, spec_set=True, side_effect=_capture_create
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "_dispatch_thread_message_asgi",
            create_autospec(
                agent_tools._dispatch_thread_message_asgi,
                spec_set=True,
                return_value=(200, {"thread_id": str(uuid4()), "run_id": str(uuid4())}),
            ),
        )

        tokens = _bind_principal(user_id=user_id, scopes=("agent:run",))
        try:
            res = await mcp_env["server"].call_tool(
                "submit_research_task",
                {"prompt": "总结本周持仓变化", "workspace_id": user_home_ws_id},
            )
        finally:
            _unbind_principal(tokens)

        assert res.is_error is False
        body = _decode_result(res)
        assert body["role"] == "chief_of_staff"
        assert body["workspace_id"] == user_home_ws_id
        assert created_meta and created_meta[0]["role"] == "chief_of_staff"
