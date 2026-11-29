"""Unit tests for sync15b SEC identity/tool pruning, comment edit guards, and migration heads."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec, patch

import pytest
from alembic.script import ScriptDirectory
from fastapi import HTTPException
from mcp.server.mcpserver import MCPServer

from mcp_servers._ownership_tools import (
    HOSTED_ACCESS_ENV,
    HOSTED_SEC_STORE_TOOLS,
    has_hosted_sec_store,
    prune_hosted_only_tools,
    register as register_ownership_tools,
)
from data_client.ginlix_data import mcp_client as ginlix_mcp_client
from ptc_agent.config.core import MCPServerConfig
from ptc_agent.core.mcp_registry import MCPServerConnector
from ptc_agent.core.sandbox.ptc_sandbox import PTCSandbox
from src.data_client.edgar_access import DEFAULT_IDENTITY, edgar_identity
from src.server.app import setup as server_setup
from src.server.app.artifacts import comments as comments_router
from src.server.app.artifacts.models import EditCommentMessageRequest
from src.server.services import data_tokens
from src.server.services.setup_settings import apply as setup_settings_apply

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

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("sec_ua", "raw_edgar", "expected"),
        [
            (
                "Everflow Research research@everflow.ai",
                "Legacy old@example.com",
                "Everflow Research research@everflow.ai",
            ),
            (
                "Everflow Research research@everflow.ai",
                "${EDGAR_IDENTITY}",
                "Everflow Research research@everflow.ai",
            ),
            (
                None,
                "   ",
                DEFAULT_IDENTITY,
            ),
            (
                "${SEC_USER_AGENT}",
                "${EDGAR_IDENTITY}",
                DEFAULT_IDENTITY,
            ),
        ],
    )
    async def test_boot_fallback_normalizes_sec_identity_before_config_load(
        self,
        monkeypatch: pytest.MonkeyPatch,
        sec_ua: str | None,
        raw_edgar: str,
        expected: str,
    ) -> None:
        if sec_ua is None:
            monkeypatch.delenv("SEC_USER_AGENT", raising=False)
        else:
            monkeypatch.setenv("SEC_USER_AGENT", sec_ua)
        monkeypatch.setenv("EDGAR_IDENTITY", raw_edgar)

        async def _fail_read_rows() -> tuple[dict[str, str], None]:
            raise RuntimeError("db unavailable at boot")

        monkeypatch.setattr(setup_settings_apply, "_read_rows", _fail_read_rows)
        clear_cache_mock = create_autospec(
            lambda: None,
            return_value=None,
        )
        monkeypatch.setattr(
            "ptc_agent.config.file_utils.clear_config_cache",
            clear_cache_mock,
        )

        await server_setup._boot_credentials_and_normalize_sec_identity()

        assert os.environ["EDGAR_IDENTITY"] == expected
        clear_cache_mock.assert_called_once_with()


class TestHostedSecStoreToolPruning:
    def _clear_hosted_env(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> Path:
        for key in (
            "LANGALPHA_DATA_URL",
            "PLATFORM_SERVICE_URL",
            "INTERNAL_SERVICE_TOKEN",
            HOSTED_ACCESS_ENV,
        ):
            monkeypatch.delenv(key, raising=False)
        token_file = tmp_path / ".mcp_tokens.json"
        monkeypatch.setattr(ginlix_mcp_client, "TOKEN_FILE", token_file)
        return token_file

    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw_url", [None, "", "   ", "${LANGALPHA_DATA_URL}"])
    async def test_prunes_hosted_only_tools_when_unconfigured(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw_url: str | None
    ) -> None:
        self._clear_hosted_env(monkeypatch, tmp_path)
        if raw_url is not None:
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
    async def test_prunes_hosted_only_tools_when_only_url_is_set(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        token_file = self._clear_hosted_env(monkeypatch, tmp_path)
        monkeypatch.setenv("LANGALPHA_DATA_URL", "https://data.langalpha.example")

        assert has_hosted_sec_store() is False

        # Even a token file containing only ginlix_data_url without access_token stays hidden.
        token_file.write_text(
            json.dumps({"ginlix_data_url": "https://data.langalpha.example"}),
            encoding="utf-8",
        )
        assert has_hosted_sec_store() is False

        # Partial deployment token issuance (missing INTERNAL_SERVICE_TOKEN) also stays hidden.
        monkeypatch.setenv("PLATFORM_SERVICE_URL", "https://platform.langalpha.example")
        assert has_hosted_sec_store() is False

        mcp = MCPServer("test-fundamentals")
        register_ownership_tools(mcp)
        hosted_names = {t.__name__ for t in HOSTED_SEC_STORE_TOOLS}
        removed = prune_hosted_only_tools(mcp)
        assert set(removed) == hosted_names
        after = {t.name for t in await mcp.list_tools()}
        assert after.isdisjoint(hosted_names)

    @pytest.mark.asyncio
    async def test_keeps_hosted_only_tools_when_deployment_hosted_access_is_complete(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._clear_hosted_env(monkeypatch, tmp_path)
        monkeypatch.setenv("LANGALPHA_DATA_URL", "https://data.langalpha.example")
        monkeypatch.setenv(HOSTED_ACCESS_ENV, "1")

        assert has_hosted_sec_store() is True
        mcp = MCPServer("test-fundamentals")
        register_ownership_tools(mcp)

        removed = prune_hosted_only_tools(mcp)
        assert removed == []

        hosted_names = {t.__name__ for t in HOSTED_SEC_STORE_TOOLS}
        after = {t.name for t in await mcp.list_tools()}
        assert hosted_names.issubset(after)

    def test_keeps_hosted_only_tools_when_token_file_has_url_and_access_token(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        token_file = self._clear_hosted_env(monkeypatch, tmp_path)
        token_file.write_text(
            json.dumps(
                {
                    "ginlix_data_url": "https://data.langalpha.example",
                    "access_token": "tok-live-123",
                }
            ),
            encoding="utf-8",
        )

        assert has_hosted_sec_store() is True

    def test_server_discovery_and_sandbox_env_share_hosted_access_predicate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LANGALPHA_DATA_URL", "https://data.langalpha.example")
        monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "svc-secret-must-not-leak-0123456789")

        cfg = MCPServerConfig(
            name="fundamentals",
            transport="stdio",
            command="uv",
            args=["run", "python", "plugins/langalpha_market_data/fundamentals_mcp_server.py"],
            env={"LANGALPHA_DATA_URL": "${LANGALPHA_DATA_URL}"},
        )
        connector = MCPServerConnector(cfg)

        class _FakeProvider:
            @classmethod
            def trusted_host(cls, _sandbox_cfg: object) -> bool:
                return False

        sandbox = object.__new__(PTCSandbox)
        sandbox._work_dir = "/home/workspace"
        sandbox.provider = _FakeProvider()
        sandbox.config = SimpleNamespace(sandbox=object())
        sandbox._builtin_servers = lambda: []

        # URL only (data_tokens.configured() == False): neither discovery nor sandbox sets flag.
        monkeypatch.setattr(data_tokens, "configured", lambda: False)
        disc_env_off = connector._prepare_env()
        sbx_env_off = sandbox._build_sandbox_env_vars({})
        assert HOSTED_ACCESS_ENV not in disc_env_off
        assert HOSTED_ACCESS_ENV not in sbx_env_off
        assert "INTERNAL_SERVICE_TOKEN" not in disc_env_off
        assert "INTERNAL_SERVICE_TOKEN" not in sbx_env_off

        # Complete deployment config (data_tokens.configured() == True): both set flag, no secret leak.
        monkeypatch.setattr(data_tokens, "configured", lambda: True)
        disc_env_on = connector._prepare_env()
        sbx_env_on = sandbox._build_sandbox_env_vars({})
        assert disc_env_on.get(HOSTED_ACCESS_ENV) == "1"
        assert sbx_env_on.get(HOSTED_ACCESS_ENV) == "1"
        assert "INTERNAL_SERVICE_TOKEN" not in disc_env_on
        assert "INTERNAL_SERVICE_TOKEN" not in sbx_env_on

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
