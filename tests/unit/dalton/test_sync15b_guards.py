"""Unit tests for sync15b SEC identity/tool pruning, comment edit guards, and migration heads."""

from __future__ import annotations

import ast
import os
from pathlib import Path
from unittest.mock import AsyncMock, create_autospec, patch

import pytest
from alembic.script import ScriptDirectory
from fastapi import HTTPException
from mcp.server.mcpserver import MCPServer

from mcp_servers._ownership_tools import (
    HOSTED_SEC_STORE_TOOLS,
    has_hosted_sec_store,
    prune_hosted_only_tools,
    register as register_ownership_tools,
)
from src.data_client.edgar_access import DEFAULT_IDENTITY, edgar_identity
from src.server.app.artifacts import comments as comments_router
from src.server.app.artifacts.models import EditCommentMessageRequest

REPO_ROOT = Path(__file__).resolve().parents[3]


class TestEdgarIdentityCompat:
    def test_prefers_sec_user_agent_and_syncs_edgar_identity(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SEC_USER_AGENT", "Everflow Research research@everflow.ai")
        monkeypatch.setenv("EDGAR_IDENTITY", "Legacy fallback@example.com")

        resolved = edgar_identity()
        assert resolved == "Everflow Research research@everflow.ai"
        assert os.environ["EDGAR_IDENTITY"] == "Everflow Research research@everflow.ai"

    def test_ignores_unexpanded_placeholders_and_falls_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SEC_USER_AGENT", "${SEC_USER_AGENT}")
        monkeypatch.setenv("EDGAR_IDENTITY", "Core Ops ops@core.example")

        assert edgar_identity() == "Core Ops ops@core.example"

    def test_both_unexpanded_uses_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SEC_USER_AGENT", "${SEC_USER_AGENT}")
        monkeypatch.setenv("EDGAR_IDENTITY", "${EDGAR_IDENTITY}")

        assert edgar_identity() == DEFAULT_IDENTITY


class TestHostedSecStoreToolPruning:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw_url", [None, "", "   ", "${LANGALPHA_DATA_URL}"])
    async def test_prunes_hosted_only_tools_when_unconfigured(
        self, monkeypatch: pytest.MonkeyPatch, raw_url: str | None
    ) -> None:
        if raw_url is None:
            monkeypatch.delenv("LANGALPHA_DATA_URL", raising=False)
        else:
            monkeypatch.setenv("LANGALPHA_DATA_URL", raw_url)

        assert has_hosted_sec_store() is False
        mcp = MCPServer("test-fundamentals")
        register_ownership_tools(mcp)

        hosted_names = {t.__name__ for t in HOSTED_SEC_STORE_TOOLS}
        before = {t.name for t in await mcp.list_tools()}
        assert hosted_names.issubset(before)

        removed = prune_hosted_only_tools(mcp)
        assert set(removed) == hosted_names

        after = {t.name for t in await mcp.list_tools()}
        assert after.isdisjoint(hosted_names)
        assert {
            "get_institutional_holders",
            "get_manager_holdings",
            "get_proposed_insider_sales",
        }.issubset(after)

    @pytest.mark.asyncio
    async def test_keeps_hosted_only_tools_when_configured(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LANGALPHA_DATA_URL", "https://data.langalpha.example")

        assert has_hosted_sec_store() is True
        mcp = MCPServer("test-fundamentals")
        register_ownership_tools(mcp)

        removed = prune_hosted_only_tools(mcp)
        assert removed == []

        hosted_names = {t.__name__ for t in HOSTED_SEC_STORE_TOOLS}
        after = {t.name for t in await mcp.list_tools()}
        assert hosted_names.issubset(after)

    def test_sandbox_sec_modules_do_not_import_src_dalton(self) -> None:
        sandbox_files = [
            REPO_ROOT / "src" / "data_client" / "edgar_access.py",
            REPO_ROOT / "mcp_servers" / "_ownership_tools.py",
            REPO_ROOT / "plugins" / "langalpha_market_data" / "fundamentals_mcp_server.py",
        ]
        for path in sandbox_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert not alias.name.startswith("src.dalton"), (
                            f"{path} must not import {alias.name}"
                        )
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    assert not mod.startswith("src.dalton"), (
                        f"{path} must not import from {mod}"
                    )


class TestEditCommentMessageGuards:
    @pytest.mark.asyncio
    async def test_refuses_when_artifact_publishing_disabled(self) -> None:
        body = EditCommentMessageRequest(body="updated text")
        with patch(
            "src.dalton.settings.is_artifact_publishing_enabled",
            return_value=False,
        ):
            with pytest.raises(HTTPException) as exc_info:
                await comments_router.edit_comment_message(
                    artifact_id="art-1",
                    comment_id="c-1",
                    message_id="m-1",
                    body=body,
                    x_user_id="user-1",
                )
        assert exc_info.value.status_code == 403
        assert exc_info.value.detail == {"code": "artifact_publishing_disabled"}

    @pytest.mark.asyncio
    async def test_refuses_external_member(self) -> None:
        body = EditCommentMessageRequest(body="updated text")
        guard_mock = create_autospec(
            comments_router._require_non_external_for_comments,
            side_effect=HTTPException(status_code=403, detail="external_forbidden"),
        )
        reached_mock = AsyncMock()
        with (
            patch(
                "src.dalton.settings.is_artifact_publishing_enabled",
                return_value=True,
            ),
            patch.object(
                comments_router,
                "_require_non_external_for_comments",
                guard_mock,
            ),
            patch.object(comments_router, "reached", reached_mock),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await comments_router.edit_comment_message(
                    artifact_id="art-1",
                    comment_id="c-1",
                    message_id="m-1",
                    body=body,
                    x_user_id="ext-user",
                )
        assert exc_info.value.status_code == 403
        guard_mock.assert_awaited_once_with("ext-user")
        reached_mock.assert_not_awaited()


class TestMigrationHeads:
    def test_upstream_and_dalton_chains_have_single_expected_heads(self) -> None:
        upstream_dir = ScriptDirectory(str(REPO_ROOT / "migrations"))
        assert upstream_dir.get_heads() == ["156"]
        rev_156 = upstream_dir.get_revision("156")
        assert rev_156 is not None and rev_156.down_revision == "155"
        rev_155 = upstream_dir.get_revision("155")
        assert rev_155 is not None and rev_155.down_revision == "154"

        dalton_dir = ScriptDirectory(str(REPO_ROOT / "src" / "dalton" / "migrations"))
        assert dalton_dir.get_heads() == ["d064"]
