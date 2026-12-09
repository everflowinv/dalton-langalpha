"""The owner's Home counts as private for personal mail and calendar.

Regression: the guard built the workspace stub without its id, so Home never
matched and fell through to the colleague-sharing checks, which treat a
workspace as shared by default. Personal tools were then refused in Home.
"""

from unittest.mock import create_autospec

import psycopg
import pytest

from src.dalton.services.personal_integration_guard import (
    _is_workspace_effectively_private_tx,
)
from src.server.database.home_workspace import get_home_workspace_id

USER = "991a99ad-0000-0000-0000-000000000001"


@pytest.mark.asyncio
async def test_owner_home_is_private_without_touching_sharing_tables() -> None:
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    assert await _is_workspace_effectively_private_tx(
        conn,
        workspace_id=get_home_workspace_id(USER),
        ws_owner=USER,
        ws_config={"sandbox_provider": "docker"},
        caller_user_id=USER,
    )
    conn.cursor.assert_not_called()


@pytest.mark.asyncio
async def test_someone_elses_home_is_not_private() -> None:
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    assert not await _is_workspace_effectively_private_tx(
        conn,
        workspace_id=get_home_workspace_id(USER),
        ws_owner=USER,
        ws_config={},
        caller_user_id="someone-else",
    )


@pytest.mark.asyncio
async def test_owners_former_home_is_private_with_dispatch_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A former Home handed over by a member removal is private to its new owner,
    as Home is, even where colleague dispatch would open their workspaces (rw)."""
    from src.dalton.services import personal_integration_guard as guard
    from src.dalton.sharing import FORMER_HOME_KEY

    monkeypatch.setattr(
        guard,
        "is_colleague_dispatch_enabled",
        create_autospec(guard.is_colleague_dispatch_enabled, return_value=True),
    )
    monkeypatch.setattr(
        guard,
        "is_dalton_sharing_auth_enabled",
        create_autospec(guard.is_dalton_sharing_auth_enabled, return_value=True),
    )
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    assert await _is_workspace_effectively_private_tx(
        conn,
        workspace_id="7c1f0000-0000-4000-8000-000000000001",
        ws_owner=USER,
        ws_config={FORMER_HOME_KEY: True},
        caller_user_id=USER,
    )
    conn.cursor.assert_not_called()
