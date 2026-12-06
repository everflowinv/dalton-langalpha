"""
Server-specific test fixtures.

Provides per-router test clients for isolated route testing.
"""

from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from tests.conftest import create_test_app


@pytest_asyncio.fixture
async def workspaces_client():
    """Client with only the workspaces router."""
    from src.server.app.workspaces import router

    app = create_test_app(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest_asyncio.fixture
async def threads_client():
    """Client with only the threads router."""
    from src.server.app.threads import router

    app = create_test_app(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest_asyncio.fixture
async def public_client():
    """Client with only the public sharing router."""
    from src.server.app.public import router

    app = create_test_app(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest_asyncio.fixture
async def users_client():
    """Client with only the users router."""
    from src.server.app.users import router

    app = create_test_app(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest_asyncio.fixture
async def watchlist_client():
    """Client with only the watchlist router."""
    from src.server.app.watchlist import router

    app = create_test_app(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest_asyncio.fixture
async def portfolio_client():
    """Client with only the portfolio router."""
    from src.server.app.portfolio import router

    app = create_test_app(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest_asyncio.fixture
async def automations_client():
    """Client with only the automations router."""
    from src.server.app.automations import router

    app = create_test_app(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest_asyncio.fixture
async def api_keys_client():
    """Client with only the api_keys router."""
    from src.server.app.api_keys import router

    app = create_test_app(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest_asyncio.fixture
async def skills_client():
    """Client with only the skills router."""
    from src.server.app.skills import router

    app = create_test_app(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest.fixture(autouse=True)
def _default_model_runs(monkeypatch):
    """``resolve_llm_config`` tests stand in a deployment default no key
    backs, for a server that runs its own default, so its refusal of one it
    cannot run (``require_runnable_default``) is left out of them. Tests of
    the refusal import the function itself, which this leaves alone."""
    monkeypatch.setattr(
        "src.server.services.llm.config.require_runnable_default", AsyncMock(return_value=None)
    )


# DALTON-HOOK(member-removal): stub dalton_member_removals active-phase lookup to None for pool-less server unit tests
def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "real_member_removal_ledger: keep the real dalton_member_removals DB query (no empty-ledger autouse stub)",
    )


@pytest.fixture(autouse=True)
def _empty_dalton_member_removal_ledger(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
):
    from unittest.mock import create_autospec

    from src.dalton.database import member_removals as member_removals_db
    from src.dalton.services import member_removal_state as removal_state

    removal_state.reset_member_removal_cache_for_test()
    if not request.node.get_closest_marker("real_member_removal_ledger"):
        monkeypatch.setattr(
            member_removals_db,
            "get_active_removal_phase",
            create_autospec(member_removals_db.get_active_removal_phase, return_value=None),
        )
    yield
    removal_state.reset_member_removal_cache_for_test()
