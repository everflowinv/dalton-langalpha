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
from data_client.langalpha_data import mcp_client as langalpha_data_mcp_client
from harness.config.core import MCPServerConfig
from harness.core.mcp_registry import MCPServerConnector
from harness.core.sandbox.sandbox import Sandbox
from src.dalton import sec_identity
from src.dalton.deployment_credentials import hooks as dc_hooks
from src.dalton.deployment_credentials import snapshot as dc_snapshot
from src.data_client.edgar_access import edgar_identity
from src.server.app import lifespan as server_lifespan
from src.server.app.artifacts import comments as comments_router
from src.server.app.artifacts.models import EditCommentMessageRequest
from src.server.services import data_tokens
from src.server.services.setup_settings import apply as setup_settings_apply
from src.server.services.setup_settings import environment as setup_env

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
        monkeypatch.setenv("EDGAR_IDENTITY", "Core Ops ops@core-research.dev")

        assert edgar_identity() == "Core Ops ops@core-research.dev"

    def test_both_unexpanded_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SEC_USER_AGENT", "${SEC_USER_AGENT}")
        monkeypatch.setenv("EDGAR_IDENTITY", "${EDGAR_IDENTITY}")

        assert edgar_identity() is None
        assert "EDGAR_IDENTITY" not in os.environ

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("dalton_enabled", "sec_ua", "raw_edgar", "expected_edgar", "expected_sec"),
        [
            (
                "1",
                "Everflow Research research@everflow.ai",
                "Legacy old@example.com",
                "Everflow Research research@everflow.ai",
                "Everflow Research research@everflow.ai",
            ),
            (
                "1",
                "Everflow Research research@everflow.ai",
                "${EDGAR_IDENTITY}",
                "Everflow Research research@everflow.ai",
                "Everflow Research research@everflow.ai",
            ),
            (
                "1",
                None,
                "   ",
                None,
                sec_identity.DEFAULT_SEC_USER_AGENT,
            ),
            (
                "1",
                "${SEC_USER_AGENT}",
                "${EDGAR_IDENTITY}",
                None,
                sec_identity.DEFAULT_SEC_USER_AGENT,
            ),
            (
                "0",
                "${SEC_USER_AGENT}",
                "${EDGAR_IDENTITY}",
                None,
                None,
            ),
        ],
    )
    async def test_boot_fallback_normalizes_sec_identity_before_config_load(
        self,
        monkeypatch: pytest.MonkeyPatch,
        dalton_enabled: str,
        sec_ua: str | None,
        raw_edgar: str,
        expected_edgar: str | None,
        expected_sec: str | None,
    ) -> None:
        orig_sec_env = {k: os.environ.get(k) for k in sec_identity.SEC_IDENTITY_ENV_KEYS}
        for key in sec_identity.SEC_IDENTITY_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("DALTON_ENABLED", dalton_enabled)
        monkeypatch.setattr(setup_env, "_at_start", None)
        dc_snapshot.reset_active_snapshot_for_test()
        if sec_ua is not None:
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
            "harness.config.file_utils.clear_config_cache",
            clear_cache_mock,
        )

        try:
            await server_lifespan._boot_credentials_and_normalize_sec_identity()

            assert os.environ.get("EDGAR_IDENTITY") == expected_edgar
            assert os.environ.get("SEC_USER_AGENT") == expected_sec
            clear_cache_mock.assert_called_once_with()

            # Subsequent in-process EDGAR sync and Dalton env sync must never restore placeholders.
            if dalton_enabled == "1":
                expected_sync = expected_sec or sec_identity.DEFAULT_SEC_USER_AGENT
                assert sec_identity.ensure_edgar_identity_env() == expected_sync
                dc_hooks.sync_sec_identity_env()
                assert os.environ["SEC_USER_AGENT"] == expected_sync
                assert os.environ["EDGAR_IDENTITY"] == expected_sync
        finally:
            dc_snapshot.reset_active_snapshot_for_test()
            for key, prev in orig_sec_env.items():
                if prev is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = prev

    def test_dalton_sec_mcp_server_skips_unexpanded_placeholders(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "dalton_sec_mcp_server_under_test",
            REPO_ROOT / "plugins" / "dalton_sec" / "dalton_sec_mcp_server.py",
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        monkeypatch.setenv("SEC_USER_AGENT", "${SEC_USER_AGENT}")
        monkeypatch.setenv("EDGAR_IDENTITY", "Core Ops ops@core.example")
        assert mod._sec_user_agent() == "Core Ops ops@core.example"

        monkeypatch.setenv("EDGAR_IDENTITY", "${EDGAR_IDENTITY}")
        assert mod._sec_user_agent() == sec_identity.DEFAULT_SEC_USER_AGENT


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
        monkeypatch.setattr(langalpha_data_mcp_client, "TOKEN_FILE", token_file)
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

        sandbox = object.__new__(Sandbox)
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

    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw_token", ["", "   ", "\t\n", "${INTERNAL_SERVICE_TOKEN}"])
    async def test_real_configured_rejects_blank_and_placeholder_token_and_hides_hosted_tools(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw_token: str
    ) -> None:
        """Host data_tokens.configured(), discovery env, sandbox env, and MCP pruning share one check."""
        self._clear_hosted_env(monkeypatch, tmp_path)
        monkeypatch.setattr(data_tokens, "PLATFORM_SERVICE_URL", "https://platform.langalpha.example")
        monkeypatch.setattr(data_tokens, "LANGALPHA_DATA_URL", "https://data.langalpha.example")
        monkeypatch.setenv("LANGALPHA_DATA_URL", "https://data.langalpha.example")
        monkeypatch.setenv("PLATFORM_SERVICE_URL", "https://platform.langalpha.example")
        monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", raw_token)

        assert data_tokens.configured() is False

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

        sandbox = object.__new__(Sandbox)
        sandbox._work_dir = "/home/workspace"
        sandbox.provider = _FakeProvider()
        sandbox.config = SimpleNamespace(sandbox=object())
        sandbox._builtin_servers = lambda: []

        disc_env = connector._prepare_env()
        sbx_env = sandbox._build_sandbox_env_vars({})
        assert HOSTED_ACCESS_ENV not in disc_env
        assert HOSTED_ACCESS_ENV not in sbx_env
        assert "INTERNAL_SERVICE_TOKEN" not in disc_env
        assert "INTERNAL_SERVICE_TOKEN" not in sbx_env

        # Simulate the discovery subprocess environment directly.
        with patch.dict(os.environ, disc_env, clear=True):
            assert has_hosted_sec_store() is False
            mcp = MCPServer("test-fundamentals-blank-token")
            register_ownership_tools(mcp)
            hosted_names = {t.__name__ for t in HOSTED_SEC_STORE_TOOLS}
            removed = prune_hosted_only_tools(mcp)
            assert set(removed) == hosted_names
            after = {t.name for t in await mcp.list_tools()}
            assert after.isdisjoint(hosted_names)

        # With a real token, real data_tokens.configured() enables discovery and keeps all 3 tools.
        monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "real-service-token-0123456789")
        assert data_tokens.configured() is True
        disc_env_valid = connector._prepare_env()
        sbx_env_valid = sandbox._build_sandbox_env_vars({})
        assert disc_env_valid.get(HOSTED_ACCESS_ENV) == "1"
        assert sbx_env_valid.get(HOSTED_ACCESS_ENV) == "1"
        assert "INTERNAL_SERVICE_TOKEN" not in disc_env_valid
        assert "INTERNAL_SERVICE_TOKEN" not in sbx_env_valid
        with patch.dict(os.environ, disc_env_valid, clear=True):
            assert has_hosted_sec_store() is True
            mcp_ok = MCPServer("test-fundamentals-valid-token")
            register_ownership_tools(mcp_ok)
            assert prune_hosted_only_tools(mcp_ok) == []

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
        assert upstream_dir.get_heads() == ["164"]
        rev_164 = upstream_dir.get_revision("164")
        assert rev_164 is not None and rev_164.down_revision == "163"
        rev_163 = upstream_dir.get_revision("163")
        assert rev_163 is not None and rev_163.down_revision == "162"
        rev_162 = upstream_dir.get_revision("162")
        assert rev_162 is not None and rev_162.down_revision == "161"
        rev_161 = upstream_dir.get_revision("161")
        assert rev_161 is not None and rev_161.down_revision == "160"
        rev_160 = upstream_dir.get_revision("160")
        assert rev_160 is not None and rev_160.down_revision == "159"
        rev_159 = upstream_dir.get_revision("159")
        assert rev_159 is not None and rev_159.down_revision == "158"
        rev_158 = upstream_dir.get_revision("158")
        assert rev_158 is not None and rev_158.down_revision == "157"
        rev_157 = upstream_dir.get_revision("157")
        assert rev_157 is not None and rev_157.down_revision == "156"
        rev_156 = upstream_dir.get_revision("156")
        assert rev_156 is not None and rev_156.down_revision == "155"
        rev_155 = upstream_dir.get_revision("155")
        assert rev_155 is not None and rev_155.down_revision == "154"

        dalton_dir = ScriptDirectory(str(REPO_ROOT / "src" / "dalton" / "migrations"))
        assert dalton_dir.get_heads() == ["d081"]
        assert dalton_dir.get_revision("d081").down_revision == "d080"
        assert dalton_dir.get_revision("d080").down_revision == "d079"
        assert dalton_dir.get_revision("d079").down_revision == "d078"
        assert dalton_dir.get_revision("d078").down_revision == "d077"
        assert dalton_dir.get_revision("d077").down_revision == "d076"
        assert dalton_dir.get_revision("d076").down_revision == "d075"
        assert dalton_dir.get_revision("d075").down_revision == "d074"
        rev_d074 = dalton_dir.get_revision("d074")
        assert rev_d074 is not None and rev_d074.down_revision == "d073"
        rev_d073 = dalton_dir.get_revision("d073")
        assert rev_d073 is not None and rev_d073.down_revision == "d072"
        rev_d072 = dalton_dir.get_revision("d072")
        assert rev_d072 is not None and rev_d072.down_revision == "d071"
        rev_d071 = dalton_dir.get_revision("d071")
        assert rev_d071 is not None and rev_d071.down_revision == "d070"
        rev_d070 = dalton_dir.get_revision("d070")
        assert rev_d070 is not None and rev_d070.down_revision == "d069"
        rev_d069 = dalton_dir.get_revision("d069")
        assert rev_d069 is not None and rev_d069.down_revision == "d068"
        rev_d066 = dalton_dir.get_revision("d066")
        assert rev_d066 is not None and rev_d066.down_revision == "d065"
        rev_d067 = dalton_dir.get_revision("d067")
        assert rev_d067 is not None and rev_d067.down_revision == "d066"
        rev_d065 = dalton_dir.get_revision("d065")
        assert rev_d065 is not None and rev_d065.down_revision == "d064"
