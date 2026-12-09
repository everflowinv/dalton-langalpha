"""A process the server did not start installs the agent parts before it loads
its config (``ensure_agent_runtime``), so a pack's subagent the config enables
(``data-prep``) is not read as undefined. Standalone core e2e 4e (sync18)."""

from __future__ import annotations

import pytest

from harness.agent import parts
from harness.config import load_from_files
from src.dalton.llm.complete import ensure_agent_runtime


@pytest.fixture
def no_parts_installed():
    before = parts.installed(), parts.absent()
    parts.install((), absent=())
    try:
        yield
    finally:
        parts.install(before[0], absent=before[1])


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["", "core"])
async def test_a_bare_process_loads_its_config_once_the_runtime_is_installed(
    no_parts_installed, monkeypatch, profile
):
    monkeypatch.setenv("DALTON_PROFILE", profile)

    with pytest.raises(ValueError, match="'data-prep' in 'enabled' list but not defined"):
        await load_from_files()

    ensure_agent_runtime()
    config = await load_from_files()

    assert parts.installed()
    assert config.subagents.enabled
