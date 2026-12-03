"""Shared doubles for the dalton unit suite.

The publish audit routes its CPU phases through the killable subprocess runner
(``src.dalton/heavy_compute``). In unit tests that runner is replaced with an
off-loop executor: the phases' own logic (deadline checks included) still runs,
while the suite stays fast and hermetic. The runner itself has its own direct
tests in ``test_heavy_compute.py`` and one whole-audit test in
``test_audit_real_subprocess.py``, which DO NOT go through this fixture —
mark a test with ``@pytest.mark.real_heavy_subprocess`` to keep the real runner.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton.heavy_compute import run_in_heavy_subprocess


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--update-everflow-snapshots",
        action="store_true",
        default=False,
        help="Regenerate Everflow profile parity snapshot baselines under tests/unit/dalton/snapshots/everflow/.",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "real_heavy_subprocess: keep the real killable-subprocess runner (no inline double)",
    )
    config.addinivalue_line(
        "markers",
        "real_external_access_db: keep the real Postgres external-access override loader & host DB pool",
    )


async def _run_off_loop(
    fn: Any,
    /,
    *args: Any,
    timeout_s: float | None = None,
    deadline: float | None = None,
    label: str = "",
    **kwargs: Any,
) -> Any:
    # In a thread, like the real runner's wait pool: the audit's hotspots must
    # stay off the event loop even under the double
    # (test_audit_config_and_offload asserts exactly that).
    return await asyncio.to_thread(fn, *args, **kwargs)


@pytest.fixture(autouse=True)
def inline_heavy_compute(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    if request.node.get_closest_marker("real_heavy_subprocess"):
        # The real runner: spawn, pickle, and child imports are exactly what
        # the marked test means to exercise.
        yield
        return
    runner = create_autospec(run_in_heavy_subprocess, side_effect=_run_off_loop)
    from src.dalton.publish import audit as audit_mod
    from src.dalton.publish import service as service_mod

    monkeypatch.setattr(audit_mod, "run_in_heavy_subprocess", runner)
    monkeypatch.setattr(service_mod, "run_in_heavy_subprocess", runner)
    yield


@pytest.fixture(autouse=True)
def _isolated_bridge_env_file(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Point the bridge at an empty env file, never the machine's real one.

    The bridge loads ``DALTON_BRIDGE_ENV_FILE`` (default
    ``~/.config/dalton/researchdata-bridge.env``) into ``os.environ`` when it
    builds its config. Read in a unit test, real tokens and Seed-ASR / TOS keys
    would land in the test process and switch the ASR worker from the fake to
    the real one. A test that needs file-backed settings writes its own file.
    """
    empty = tmp_path_factory.getbasetemp() / "isolated-bridge.env"
    empty.touch(exist_ok=True)
    monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", str(empty))


@pytest.fixture(autouse=True)
def _isolated_alphaengine_ledger_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep AlphaEngine usage ledger and search cache inside per-test `tmp_path`."""
    monkeypatch.setenv(
        "DALTON_ALPHAENGINE_USAGE_FILE",
        str(tmp_path / "alphaengine_usage.jsonl"),
    )
    monkeypatch.setenv(
        "DALTON_ALPHAENGINE_CACHE_DB",
        str(tmp_path / "alphaengine_search_cache.sqlite3"),
    )
    monkeypatch.setenv(
        "DALTON_BRIDGE_CACHE_DIR",
        str(tmp_path / "bridge_cache"),
    )


@pytest.fixture(autouse=True)
def _no_claimed_signals_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Preflight now looks up the execution's own claimed signals first (restart
    recovery). Unit tests that drive preflight without a database get "none
    claimed" unless they patch ``list_signals_claimed_by`` themselves; tests of
    the real SQL call the saved function object directly."""
    from src.dalton.database import watch as watch_db

    monkeypatch.setattr(
        watch_db,
        "list_signals_claimed_by",
        create_autospec(watch_db.list_signals_claimed_by, return_value=[]),
    )


@pytest.fixture(autouse=True)
def _isolated_deployment_credential_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep setup_settings startup env snapshot and active credential snapshot hermetic per test.

    Tests that exercise endpoints or helpers calling ``setup_env._snapshot()`` /
    ``take_snapshot()`` would otherwise leave ``setup_env._at_start`` non-None for
    subsequent pre-boot tests in the same pytest worker.
    """
    from src.dalton.deployment_credentials import snapshot as dc_snapshot
    from src.server.services.setup_settings import environment as setup_env

    monkeypatch.setattr(setup_env, "_at_start", None)
    dc_snapshot.reset_active_snapshot_for_test()
    yield
    dc_snapshot.reset_active_snapshot_for_test()


@pytest.fixture(autouse=True)
def _no_external_access_db_overrides_by_default(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stub Postgres external-access override loads to ``{}`` for hermetic unit tests.

    In production ``dalton-research-host`` and ``researchdata_bridge`` read saved
    overrides from Postgres (failing closed on cold start if Postgres is unreachable).
    Unit tests block TCP sockets via ``pytest-socket``, so tests that exercise
    unrelated routes receive a clean empty override map unless marked with
    ``@pytest.mark.real_external_access_db``.
    """
    if request.node.get_closest_marker("real_external_access_db"):
        return
    from src.dalton import research_source_access as rsa
    from src.dalton.research_host import app as rh_app

    monkeypatch.setattr(
        rsa,
        "_load_overrides_from_db",
        create_autospec(rsa._load_overrides_from_db, return_value={}),
    )
    monkeypatch.setattr(
        rh_app.ResearchHostRuntime,
        "open_db_pool",
        create_autospec(rh_app.ResearchHostRuntime.open_db_pool, return_value=None),
    )
