"""Socket tripwire: unit tests must not reach real network endpoints.

A mock that silently stops intercepting (e.g. after a module move breaks a
patch target) fails OPEN — the test goes green against live I/O. Blocking
socket creation turns that failure mode into a loud error. AF_UNIX stays
allowed: asyncio's event loop self-pipe is a unix socketpair.
"""

import contextlib
from pathlib import Path

import pytest
import pytest_socket


@pytest.fixture(autouse=True)
def _no_real_sockets(request, monkeypatch):  # DALTON-HOOK(test-isolation): monkeypatch for keepalive env
    if request.node.get_closest_marker("enable_socket"):
        yield
        return
    # DALTON-HOOK(test-isolation): langchain_openai probes kernel TCP keepalive options via socket.socket(AF_INET)
    # whenever no proxy env is present; keep it off while unit sockets are blocked.
    monkeypatch.setenv("LANGCHAIN_OPENAI_TCP_KEEPALIVE", "0")
    pytest_socket.disable_socket(allow_unix_socket=True)
    yield
    pytest_socket.enable_socket()


@pytest.fixture(autouse=True)
def _reader_pool_follows_cache_client(monkeypatch):
    """Alias the dedicated stream-reader pool onto the injected cache client.

    Blocking XREADs moved off the cache pool in production, but unit tests
    inject their fakes through ``get_cache_client``. Without this the readers
    would build a real ``BlockingConnectionPool`` and block inside XREAD; the
    accessor deliberately has no cache fallback of its own.

    One seam, and it follows whichever client the caller resolved, because the
    accessor is handed that client rather than looking one up. A test wanting
    real reader-pool behavior overrides this single symbol.
    """
    from src.utils.cache import stream_pool

    async def _reader(cache):
        return getattr(cache, "client", None)

    monkeypatch.setattr(stream_pool, "get_stream_reader_client", _reader)


@pytest.fixture(autouse=True)
def _empty_user_skill_bundle(monkeypatch):
    """Stub the per-turn user-skill bundle to empty for unit tests.

    ``resolve_llm_config`` loads it from Postgres on every turn; unit tests
    have no pool. Both binding sites are patched: the package attribute the
    lazy imports resolve, and the defining module's global that
    ``sandbox_skill_sync_params`` calls. Tests *about* the bundle itself put
    the real function back — see ``server/services/user_skills/conftest.py``.
    """
    from src.server.services import user_skills
    from src.server.services.user_skills import materialize

    async def _empty(user_id, workspace_id=None):
        return user_skills.EMPTY_USER_SKILL_BUNDLE

    monkeypatch.setattr(user_skills, "load_user_skill_bundle", _empty)
    monkeypatch.setattr(materialize, "load_user_skill_bundle", _empty)


@pytest.fixture(autouse=True)
def _no_user_subagents(monkeypatch):
    """Stub each user's subagent rows, and their plugins' subagents, to none
    for unit tests.

    ``resolve_llm_config`` reads them from Postgres on every agent turn, and
    unit tests have no pool. A user with no rows is also the case whose turn
    must match a build that never read any.
    """
    from src.server.database import plugin_subagents, user_subagents

    async def _none(user_id, *, conn=None):
        return []

    @contextlib.asynccontextmanager
    async def _no_snapshot():
        yield None

    monkeypatch.setattr(user_subagents, "list_user_subagents", _none)
    monkeypatch.setattr(plugin_subagents, "list_user_plugin_subagents", _none)
    monkeypatch.setattr(plugin_subagents, "subagents_snapshot", _no_snapshot)


@pytest.fixture(autouse=True)
def _no_host_claude_code_managed(monkeypatch, tmp_path_factory):
    """Point Claude Code's managed-settings paths at folders that do not exist.

    The check runs the real script, so on a machine with an organization's
    managed settings installed (``/etc/claude-code``) every computer the
    tests stand up, the backend's own included, would read as policy-blocked.
    Tests *about* the check set these paths themselves.
    """
    from harness.core import claude_code_managed

    empty = tmp_path_factory.getbasetemp() / "no-claude-code-managed"
    for name in ("CLAUDE_CODE_MANAGED_DIR_LINUX", "CLAUDE_CODE_MANAGED_DIR_MAC", "MAC_MANAGED_PREFERENCES_DIR"):
        monkeypatch.setattr(claude_code_managed, name, str(empty / name))


@pytest.fixture(autouse=True)
def _no_claude_plan_rows(monkeypatch):
    """Stub the Claude plan's rows (``claude_code_plan``) to none for unit tests.

    Settings, admission, every token save and removal, and a Claude Code
    run's reports read or write them, and unit tests have no pool. A test
    about the plan state installs its own store over this one.
    """
    from src.server.database import claude_code_plan

    async def _none(*_args, **_kwargs):
        return None

    async def _kept(*_args, **_kwargs):
        return True

    async def _no_rows(user_id, credentials=None):
        return {}

    monkeypatch.setattr(claude_code_plan, "forget_plan", _none)
    monkeypatch.setattr(claude_code_plan, "drop_plan", _none)
    monkeypatch.setattr(claude_code_plan, "update_plan", _kept)
    monkeypatch.setattr(claude_code_plan, "get_plans", _no_rows)


@pytest.fixture(scope="session")
def shipped_skill_md():
    """Locate a shipped skill's SKILL.md on disk, by name.

    A registry entry's ``skill_md_path`` is where the *agent* reaches the file
    inside a sandbox, not where this repo keeps it: the shipped skills live in
    the bundle that declares them, and the sync flattens every source into one
    directory. Joining that suffix onto the repo root reads as correct and is
    not, so the lookup asks the bundles instead.
    """
    from harness.config.plugins import bundled_skill_dirs

    def find(name: str) -> Path:
        for root in bundled_skill_dirs():
            candidate = root / name / "SKILL.md"
            if candidate.is_file():
                return candidate
        raise AssertionError(f"no bundle ships a {name!r} skill")

    return find


@pytest.fixture(autouse=True)
def _config_caches_follow_the_test():
    """A test that loads config (often after switching APP_ENV / DALTON_PROFILE)
    leaves the result cached: the infrastructure config and the YAML file cache are
    not keyed by profile. monkeypatch restores the environment but not the caches,
    so a later test in the same worker would read that overlay. Clear them whenever
    this test loaded config; tests that load nothing pay nothing.
    """
    import src.config.core as config_core
    from ptc_agent.config import file_utils

    if not _CACHED_LOADER:
        # The lru_cache-wrapped loader as first imported, before any test patches it.
        _CACHED_LOADER.append(config_core.load_infrastructure_config)

    def _state() -> tuple[int, int]:
        return (_CACHED_LOADER[0].cache_info().misses, len(file_utils._config_cache))

    before = _state()
    yield
    if _state() != before:
        config_core.clear_config_cache()
        # Reload under the restored environment, so the next test finds the caches
        # warm (some tests patch os.getenv wholesale and must not trigger a reload).
        with contextlib.suppress(Exception):
            config_core.load_infrastructure_config()


_CACHED_LOADER: list = []


# DALTON-HOOK(deployment-credentials): reset the startup env snapshot and the active
# deployment-credential snapshot around every unit test, not only under tests/unit/dalton.
# Any code path that calls setup_env._snapshot() takes the snapshot lazily; left set, it
# makes later tests in the same worker ignore their monkeypatched env (e.g. FIRECRAWL_API_KEY).
@pytest.fixture(autouse=True)
def _dalton_reset_deployment_credential_snapshot(monkeypatch: pytest.MonkeyPatch):
    try:
        from src.dalton.deployment_credentials import snapshot as dc_snapshot
        from src.server.services.setup_settings import environment as setup_env
    except Exception:
        yield
        return
    monkeypatch.setattr(setup_env, "_at_start", None)
    dc_snapshot.reset_active_snapshot_for_test()
    yield
    dc_snapshot.reset_active_snapshot_for_test()


# DALTON-HOOK(wakeups): the skill and plugin listings read the reader's own
# feature flags, which needs the prefs database; a route test that has none
# lists by the deployment gate instead.
@pytest.fixture
def deployment_feature_gate(monkeypatch: pytest.MonkeyPatch):
    from unittest.mock import create_autospec

    from src.config.features import is_feature_enabled_system
    import src.dalton.skill_feature_gate as gate
    import src.server.app.skills as skills_app

    async def _resolver(user_id: str):
        return is_feature_enabled_system

    stand_in = create_autospec(gate.reader_feature_gate, side_effect=_resolver)
    monkeypatch.setattr(gate, "reader_feature_gate", stand_in)
    monkeypatch.setattr(skills_app, "reader_feature_gate", stand_in)
    return stand_in


def _coverage_units_false_code() -> bool:
    return False


# DALTON-HOOK(coverage-units): opt-in fixture for unit tests that exercise coverage-unit
# registry paths against the real capability-backed `is_coverage_units_enabled()`.
@pytest.fixture
def coverage_units_enabled():
    return None


# DALTON-HOOK(coverage-units): keep coverage-unit registry lookups off by default in unit
# tests so DB-less tests do not hit `coverage_units` without a pool, while leaving
# `CapabilityId.COLLEAGUE_SHARING` active for team-sharing/dispatch/parity tests. Swapping
# `__code__` in place on the single function object covers every import-time and mid-test
# alias without scanning `sys.modules`, and monkeypatch restores it cleanly on teardown.
@pytest.fixture(autouse=True)
def _coverage_units_disabled_by_default(request, monkeypatch: pytest.MonkeyPatch):
    if "coverage_units_enabled" in request.fixturenames:
        return
    try:
        from src.dalton import settings as dalton_settings
    except Exception:
        return
    monkeypatch.setattr(
        dalton_settings.is_coverage_units_enabled,
        "__code__",
        _coverage_units_false_code.__code__,
    )
