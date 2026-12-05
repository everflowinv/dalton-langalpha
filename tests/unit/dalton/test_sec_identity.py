"""Unit tests for unified SEC EDGAR identity resolution (§2.4 ①)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import create_autospec

import pytest

from src.dalton import sec_identity
from src.dalton.data_jobs import task_config
from src.dalton.deployment_credentials import catalog as dc_catalog
from src.dalton.deployment_credentials import hooks as dc_hooks
from src.dalton.deployment_credentials import snapshot as dc_snapshot
from src.server.services.setup_settings import environment as setup_env

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _clean_sec_state(monkeypatch: pytest.MonkeyPatch) -> None:
    orig_sec_env = {k: os.environ.get(k) for k in sec_identity.SEC_IDENTITY_ENV_KEYS}
    for key in sec_identity.SEC_IDENTITY_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(setup_env, "_at_start", None)
    dc_snapshot.reset_active_snapshot_for_test()
    monkeypatch.setattr(sec_identity, "_warned_placeholder", False)
    yield
    dc_snapshot.reset_active_snapshot_for_test()
    for key, prev in orig_sec_env.items():
        if prev is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = prev


def test_sec_identity_four_alias_precedence_and_neutral_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No env set -> neutral placeholder, configured=False
    identity, configured = sec_identity.resolve_sec_user_agent()
    assert identity == sec_identity.DEFAULT_SEC_USER_AGENT
    assert configured is False

    # Lowest precedence: DALTON_DATA_TASK_SEC_USER_AGENT
    monkeypatch.setenv("DALTON_DATA_TASK_SEC_USER_AGENT", "TaskOrg task@example.com")
    assert sec_identity.resolve_sec_user_agent() == ("TaskOrg task@example.com", True)

    # DALTON_SEC_USER_AGENT beats DALTON_DATA_TASK_SEC_USER_AGENT
    monkeypatch.setenv("DALTON_SEC_USER_AGENT", "DaltonOrg dalton@example.com")
    assert sec_identity.resolve_sec_user_agent() == ("DaltonOrg dalton@example.com", True)

    # EDGAR_IDENTITY beats DALTON_SEC_USER_AGENT
    monkeypatch.setenv("EDGAR_IDENTITY", "EdgarOrg edgar@example.com")
    assert sec_identity.resolve_sec_user_agent() == ("EdgarOrg edgar@example.com", True)

    # SEC_USER_AGENT has highest precedence
    monkeypatch.setenv("SEC_USER_AGENT", "CanonicalOrg canonical@example.com")
    assert sec_identity.resolve_sec_user_agent() == ("CanonicalOrg canonical@example.com", True)


def test_sec_identity_snapshot_update_and_clear_take_effect_immediately_without_sticky_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 2)
    monkeypatch.setattr(setup_env, "_at_start", {})

    # 1. Save in DB snapshot -> resolve + sync_sec_identity_env updates both os.environ keys
    dc_snapshot.set_active_snapshot(
        dc_snapshot.build_snapshot(1, {"SEC_USER_AGENT": "WebOrg web@example.com"})
    )
    assert sec_identity.resolve_sec_user_agent() == ("WebOrg web@example.com", True)
    changed = dc_hooks.sync_sec_identity_env()
    assert changed == {"SEC_USER_AGENT", "EDGAR_IDENTITY"}
    assert sec_identity.os.environ["SEC_USER_AGENT"] == "WebOrg web@example.com"
    assert sec_identity.os.environ["EDGAR_IDENTITY"] == "WebOrg web@example.com"

    # 2. Clear in DB snapshot -> immediately reverts to DEFAULT_SEC_USER_AGENT (no sticky os.environ!)
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(2, {}))
    assert sec_identity.resolve_sec_user_agent() == (sec_identity.DEFAULT_SEC_USER_AGENT, False)
    changed_clear = dc_hooks.sync_sec_identity_env()
    assert changed_clear == {"SEC_USER_AGENT", "EDGAR_IDENTITY"}
    assert sec_identity.os.environ["SEC_USER_AGENT"] == sec_identity.DEFAULT_SEC_USER_AGENT
    assert sec_identity.os.environ["EDGAR_IDENTITY"] == sec_identity.DEFAULT_SEC_USER_AGENT

    # 3. Startup alias in _at_start wins over DB snapshot
    monkeypatch.setattr(setup_env, "_at_start", {"EDGAR_IDENTITY": "EnvOrg env@example.com"})
    dc_snapshot.set_active_snapshot(
        dc_snapshot.build_snapshot(3, {"SEC_USER_AGENT": "WebOrg web@example.com"})
    )
    assert sec_identity.resolve_sec_user_agent() == ("EnvOrg env@example.com", True)


def test_edgar_module_import_does_not_mutate_os_environ() -> None:
    """Importing src.tools.sec.edgar in a fresh interpreter must NOT write EDGAR_IDENTITY."""
    env = {
        k: v
        for k, v in sec_identity.os.environ.items()
        if k not in sec_identity.SEC_IDENTITY_ENV_KEYS
    }
    code = (
        "import os; "
        "import src.tools.sec.edgar; "
        "print('PRESENT' if 'EDGAR_IDENTITY' in os.environ else 'ABSENT')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip().splitlines()[-1] == "ABSENT"


def test_edgar_ensure_syncs_lazily_and_consumers_read_unified_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.autonomy.probes import sec as sec_probe
    from src.server.app import sec_proxy

    monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 2)
    monkeypatch.setattr(setup_env, "_at_start", {})
    dc_snapshot.set_active_snapshot(
        dc_snapshot.build_snapshot(4, {"SEC_USER_AGENT": "UnifiedCo sec@unified-research.dev"})
    )

    assert "EDGAR_IDENTITY" not in sec_identity.os.environ
    synced = sec_identity.ensure_edgar_identity_env()
    assert synced == "UnifiedCo sec@unified-research.dev"
    assert sec_identity.os.environ["EDGAR_IDENTITY"] == "UnifiedCo sec@unified-research.dev"

    # sec_proxy sends unified SEC User-Agent header on outbound SEC requests
    import asyncio
    import httpx

    orig_async_client = httpx.AsyncClient
    proxy_headers: list[str] = []

    async def _fake_proxy_get(url: str, headers: dict[str, str] | None = None, **kwargs: object):
        _ = kwargs
        if headers and "User-Agent" in headers:
            proxy_headers.append(headers["User-Agent"])
        return httpx.Response(
            200,
            text="<html>ok</html>",
            headers={"content-type": "text/html"},
            request=httpx.Request("GET", url),
        )

    fake_proxy_client = create_autospec(orig_async_client, instance=True)
    fake_proxy_client.get.side_effect = _fake_proxy_get
    fake_proxy_client.__aenter__.return_value = fake_proxy_client
    fake_proxy_client.__aexit__.return_value = False
    monkeypatch.setattr(
        sec_proxy.httpx,
        "AsyncClient",
        create_autospec(orig_async_client, return_value=fake_proxy_client),
    )
    asyncio.run(
        sec_proxy.proxy_sec_document(
            url="https://www.sec.gov/Archives/edgar/data/320193/index.htm",
        )
    )
    assert proxy_headers == ["UnifiedCo sec@unified-research.dev"]

    # task_config unifies all 4 container SEC env vars
    forwarded = task_config.collect_container_data_task_env()
    for key in sec_identity.SEC_IDENTITY_ENV_KEYS:
        assert forwarded[key] == "UnifiedCo sec@unified-research.dev"

    # sec_probe reads unified identity when building SEC HTTP request headers
    captured: list[str] = []

    async def _fake_get(url: str, **kwargs: object) -> httpx.Response:
        _ = kwargs
        return httpx.Response(
            200,
            json={"0": {"cik_str": 320193, "ticker": "ZZTEST"}},
            request=httpx.Request("GET", url),
        )

    fake_client = create_autospec(orig_async_client, instance=True)
    fake_client.get.side_effect = _fake_get
    fake_client.__aenter__.return_value = fake_client
    fake_client.__aexit__.return_value = False

    def _capture_client(*args: object, **kwargs: object):
        _ = args
        headers = kwargs.get("headers")
        if isinstance(headers, dict) and "User-Agent" in headers:
            captured.append(str(headers["User-Agent"]))
        return fake_client

    monkeypatch.setattr(
        sec_probe.httpx,
        "AsyncClient",
        create_autospec(orig_async_client, side_effect=_capture_client),
    )
    monkeypatch.setattr(
        sec_probe,
        "_lookup_local_cik",
        create_autospec(sec_probe._lookup_local_cik, return_value=None),
    )
    sec_probe._SEC_TICKERS_CACHE.pop("ZZTEST", None)
    cik = asyncio.run(sec_probe.resolve_company_cik("ZZTEST"))
    assert cik == "0000320193"
    assert captured == ["UnifiedCo sec@unified-research.dev"]


def test_dalton_sec_mcp_json_passes_both_sec_user_agent_and_edgar_identity() -> None:
    mcp_json = json.loads((REPO_ROOT / "plugins" / "dalton_sec" / "mcp.json").read_text(encoding="utf-8"))
    env_block = mcp_json["mcpServers"]["dalton_sec"]["env"]
    assert env_block["SEC_USER_AGENT"] == "${SEC_USER_AGENT}"
    assert env_block["EDGAR_IDENTITY"] == "${EDGAR_IDENTITY}"


def test_sec_identity_shared_header_validation_rejects_control_and_non_ascii_in_backend_and_subprocess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Shared header validator rejects control characters and non-ASCII with explicit codes
    assert sec_identity.validate_sec_user_agent_header("Acme\r\nEvil a@b.com") == (
        None,
        "non_printable",
    )
    assert sec_identity.validate_sec_user_agent_header("测试机构 contact@example.com") == (
        None,
        "non_ascii_header",
    )
    assert sec_identity.validate_sec_user_agent_value("测试机构 contact@example.com") == (
        None,
        "non_ascii_header",
    )
    assert sec_identity.validate_sec_user_agent_value("Acme\x00Org contact@example.com") == (
        None,
        "non_printable",
    )
    assert sec_identity.validate_sec_user_agent_value("AcmeResearch contact@acme-research.dev") == (
        "AcmeResearch contact@acme-research.dev",
        None,
    )

    # Backend Dalton path routes through get_credential_group("sec_identity") and matches its validation
    monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 2)
    monkeypatch.setattr(setup_env, "_at_start", {"EDGAR_IDENTITY": "Bad\r\nHeader a@b.com"})
    group = dc_snapshot.get_credential_group("sec_identity")
    assert group.source == "env"
    assert group.ready is False
    assert sec_identity.resolve_sec_user_agent() == (sec_identity.DEFAULT_SEC_USER_AGENT, False)

    monkeypatch.setattr(setup_env, "_at_start", {"SEC_USER_AGENT": "中文机构 a@b.com"})
    group_non_ascii = dc_snapshot.get_credential_group("sec_identity")
    assert group_non_ascii.source == "env"
    assert group_non_ascii.ready is False
    assert sec_identity.resolve_sec_user_agent() == (sec_identity.DEFAULT_SEC_USER_AGENT, False)

    # Standalone subprocess / pre-boot env fallback uses the exact same header validator
    monkeypatch.setattr(setup_env, "_at_start", None)
    monkeypatch.setenv("SEC_USER_AGENT", "Subprocess\nInjected a@b.com")
    assert sec_identity.resolve_sec_user_agent() == (sec_identity.DEFAULT_SEC_USER_AGENT, False)

    monkeypatch.setenv("SEC_USER_AGENT", "中文机构 sub@example.com")
    assert sec_identity.resolve_sec_user_agent() == (sec_identity.DEFAULT_SEC_USER_AGENT, False)

    monkeypatch.setenv("SEC_USER_AGENT", "SubprocessOrg sub@example.com")
    assert sec_identity.resolve_sec_user_agent() == ("SubprocessOrg sub@example.com", True)


def test_sec_identity_rejects_leading_trailing_control_nbsp_and_control_only_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shared validator checks raw input BEFORE trimming plain ASCII spaces."""
    # Leading/trailing CR, LF, TAB -> non_printable
    for bad_ctrl in (
        "Acme contact@example.com\n",
        "Acme contact@example.com\r\n",
        "\rAcme contact@example.com",
        "\tAcme contact@example.com",
        "Acme contact@example.com\t",
    ):
        assert sec_identity.validate_sec_user_agent_header(bad_ctrl) == (None, "non_printable")
        assert sec_identity.validate_sec_user_agent_value(bad_ctrl) == (None, "non_printable")

    # Control-character-only inputs -> non_printable (NEVER treated as blank!)
    for ctrl_only in ("\r\n", "\n", "\r", "\t", " \t\n ", "\x00"):
        assert sec_identity.validate_sec_user_agent_header(ctrl_only) == (None, "non_printable")
        assert sec_identity.validate_sec_user_agent_value(ctrl_only) == (None, "non_printable")

    # Leading/trailing or standalone non-breaking space (NBSP) -> non_ascii_header
    for bad_nbsp in (
        "\u00a0Acme contact@example.com",
        "Acme contact@example.com\u00a0",
        "\u00a0",
    ):
        assert sec_identity.validate_sec_user_agent_header(bad_nbsp) == (None, "non_ascii_header")
        assert sec_identity.validate_sec_user_agent_value(bad_nbsp) == (None, "non_ascii_header")

    # Plain ASCII spaces are normalized normally, and plain-space-only counts as blank
    assert sec_identity.validate_sec_user_agent_header("   ") == (None, None)
    assert sec_identity.validate_sec_user_agent_value("   ") == (None, None)
    assert sec_identity.validate_sec_user_agent_value("  Acme contact@acme-research.dev  ") == (
        "Acme contact@acme-research.dev",
        None,
    )
    # Reserved placeholder domains (RFC 2606 / RFC 6761) are rejected on save via usable_edgar_identity
    assert sec_identity.validate_sec_user_agent_value("Desk contact@example.com") == (
        None,
        "invalid_sec_user_agent",
    )

    # Runtime backend resolution also rejects trailing newline / control-only env values
    monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 2)
    monkeypatch.setattr(setup_env, "_at_start", {"SEC_USER_AGENT": "Acme contact@example.com\n"})
    grp = dc_snapshot.get_credential_group("sec_identity")
    assert grp.source == "env" and grp.ready is False
    assert sec_identity.resolve_sec_user_agent() == (sec_identity.DEFAULT_SEC_USER_AGENT, False)

    monkeypatch.setattr(setup_env, "_at_start", {"SEC_USER_AGENT": "\r\n"})
    grp_ctrl = dc_snapshot.get_credential_group("sec_identity")
    assert grp_ctrl.source == "env" and grp_ctrl.ready is False
    assert sec_identity.resolve_sec_user_agent() == (sec_identity.DEFAULT_SEC_USER_AGENT, False)


@pytest.mark.asyncio
async def test_sec_identity_placeholder_cleanup_across_snapshot_sync_refresh_and_edgar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unexpanded ``${...}`` placeholders are treated as unset before snapshotting or syncing."""
    from src.server.services.setup_settings import apply as setup_apply

    # Header validator treats unexpanded ${...} as unset; save validator rejects it explicitly.
    assert sec_identity.validate_sec_user_agent_header("${SEC_USER_AGENT}") == (None, None)
    assert sec_identity.validate_sec_user_agent_header("  ${EDGAR_IDENTITY}  ") == (None, None)
    assert sec_identity.validate_sec_user_agent_value("${SEC_USER_AGENT}") == (
        None,
        "invalid_sec_user_agent",
    )

    # Pre-boot / non-Dalton env fallback skips placeholders.
    monkeypatch.setenv("SEC_USER_AGENT", "${SEC_USER_AGENT}")
    monkeypatch.setenv("EDGAR_IDENTITY", "Core Ops ops@core.example")
    assert sec_identity.resolve_sec_user_agent() == ("Core Ops ops@core.example", True)

    monkeypatch.setenv("EDGAR_IDENTITY", "${EDGAR_IDENTITY}")
    assert sec_identity.resolve_sec_user_agent() == (sec_identity.DEFAULT_SEC_USER_AGENT, False)

    # Dalton startup snapshot containing placeholders must NOT lock sec_identity or write placeholders back.
    monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 2)
    monkeypatch.setattr(
        setup_env,
        "_at_start",
        {"SEC_USER_AGENT": "${SEC_USER_AGENT}", "EDGAR_IDENTITY": "${EDGAR_IDENTITY}"},
    )
    assert dc_snapshot.locked_env_key_for_group("sec_identity") is None
    grp = dc_snapshot.get_credential_group("sec_identity")
    assert grp.ready is False
    assert sec_identity.resolve_sec_user_agent() == (sec_identity.DEFAULT_SEC_USER_AGENT, False)

    changed = dc_hooks.sync_sec_identity_env()
    assert changed == {"SEC_USER_AGENT", "EDGAR_IDENTITY"}
    assert sec_identity.os.environ["SEC_USER_AGENT"] == sec_identity.DEFAULT_SEC_USER_AGENT
    assert sec_identity.os.environ["EDGAR_IDENTITY"] == sec_identity.DEFAULT_SEC_USER_AGENT

    # In-process EDGAR call must not overwrite EDGAR_IDENTITY back to a placeholder.
    assert sec_identity.ensure_edgar_identity_env() == sec_identity.DEFAULT_SEC_USER_AGENT
    assert sec_identity.os.environ["EDGAR_IDENTITY"] == sec_identity.DEFAULT_SEC_USER_AGENT

    # Refresh (empty DB, then saved DB row) must never restore placeholders.
    db_rows: dict[str, str] = {}

    async def _fake_read_rows():
        return dict(db_rows), dc_hooks.DaltonReadState(
            revision=1 if not db_rows else 2,
            rows=dict(db_rows),
        )

    monkeypatch.setattr(setup_apply, "_read_rows", _fake_read_rows)
    monkeypatch.setattr(setup_apply, "_current_config", lambda: None)

    await setup_apply.refresh()
    assert sec_identity.os.environ["SEC_USER_AGENT"] == sec_identity.DEFAULT_SEC_USER_AGENT
    assert sec_identity.os.environ["EDGAR_IDENTITY"] == sec_identity.DEFAULT_SEC_USER_AGENT
    assert sec_identity.ensure_edgar_identity_env() == sec_identity.DEFAULT_SEC_USER_AGENT

    db_rows["SEC_USER_AGENT"] = "WebOrg web@example.com"
    await setup_apply.refresh()
    assert sec_identity.os.environ["SEC_USER_AGENT"] == "WebOrg web@example.com"
    assert sec_identity.os.environ["EDGAR_IDENTITY"] == "WebOrg web@example.com"
    assert sec_identity.ensure_edgar_identity_env() == "WebOrg web@example.com"

    # Placeholder on SEC_USER_AGENT with real value on EDGAR_IDENTITY falls through and locks EDGAR_IDENTITY.
    monkeypatch.setattr(
        setup_env,
        "_at_start",
        {"SEC_USER_AGENT": "${SEC_USER_AGENT}", "EDGAR_IDENTITY": "RealOrg real@example.com"},
    )
    assert dc_snapshot.locked_env_key_for_group("sec_identity") == "EDGAR_IDENTITY"
    dc_hooks.sync_sec_identity_env()
    assert sec_identity.os.environ["SEC_USER_AGENT"] == "RealOrg real@example.com"
    assert sec_identity.os.environ["EDGAR_IDENTITY"] == "RealOrg real@example.com"
