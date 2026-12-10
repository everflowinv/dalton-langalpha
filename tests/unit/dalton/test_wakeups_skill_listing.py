"""The skill listing follows the reader's own feature flags, as their turns do.

``dalton-market-watch`` is gated on ``wakeups``, an opt-in: a person who has
not turned wakeups on must not see it in the ``/`` menu, the palette or the
Plugins page, and sees it once they turn wakeups on. In a colleague's shared
workspace the visitor's flags decide, never the owner's.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import create_autospec

import pytest
from fastapi import HTTPException

import src.server.app.skills as skills_app
import src.server.services.features as features_svc
from harness.agent.middleware.skills import list_skills
from src.dalton import sharing
from src.dalton.skill_feature_gate import skills_off_for_reader

SKILL = "dalton-market-watch"
OWNER = "owner-1"
VISITOR = "visitor-2"
WORKSPACE = "ws-shared"


def _flags_stand_in(wakeups_by_user: dict[str, bool]):
    async def _flags(user_id: str, overrides: Any = None) -> dict[str, bool]:
        return {"wakeups": wakeups_by_user[user_id]}

    return create_autospec(features_svc.effective_flags_for_user, side_effect=_flags)


def _called_with(stand_in) -> list[str]:
    return [c.args[0] for c in stand_in.call_args_list]


async def _nothing_withheld(user_id: str | None) -> frozenset[str]:
    return frozenset()


@pytest.mark.asyncio
@pytest.mark.parametrize("wakeups_on", [False, True])
async def test_the_listing_follows_the_readers_wakeups_flag(
    monkeypatch: pytest.MonkeyPatch, wakeups_on: bool
) -> None:
    flags = _flags_stand_in({"u-1": wakeups_on})
    monkeypatch.setattr(features_svc, "effective_flags_for_user", flags)
    monkeypatch.setattr(
        skills_app,
        "withheld_skills",
        create_autospec(skills_app.withheld_skills, side_effect=_nothing_withheld),
    )

    # The deployment offers it, so only the reader's flag decides.
    assert SKILL in {entry["name"] for entry in list_skills()}
    listed = {entry["name"] for entry in await skills_app._offered_platform_skills("u-1")}
    assert (SKILL in listed) is wakeups_on
    assert _called_with(flags) == ["u-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("wakeups_on", [False, True])
async def test_the_plugin_card_drops_it_while_wakeups_are_off(
    monkeypatch: pytest.MonkeyPatch, wakeups_on: bool
) -> None:
    flags = _flags_stand_in({"u-1": wakeups_on})
    monkeypatch.setattr(features_svc, "effective_flags_for_user", flags)

    assert (SKILL in await skills_off_for_reader("u-1")) is not wakeups_on
    assert _called_with(flags) == ["u-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("visitor_on", "owner_on"), [(False, True), (True, False)], ids=["visitor-off", "visitor-on"]
)
async def test_a_shared_workspace_lists_by_the_visitors_flag(
    monkeypatch: pytest.MonkeyPatch, visitor_on: bool, owner_on: bool
) -> None:
    """Listing, page and Plugins card follow the visitor; the owner's flag,
    set the other way, changes nothing."""
    flags = _flags_stand_in({VISITOR: visitor_on, OWNER: owner_on})
    monkeypatch.setattr(features_svc, "effective_flags_for_user", flags)

    async def _access(ws_id: str, uid: str, *, channel: str, need: str) -> dict[str, Any]:
        return {"workspace_id": ws_id, "user_id": OWNER}

    async def _none(*args: Any, **kwargs: Any) -> Any:
        return None

    async def _empty_set(uid: str) -> set[str]:
        return set()

    async def _empty_map(uid: str) -> dict[str, str]:
        return {}

    async def _no_rows(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []

    async def _no_ws_disables(ws_id: str) -> set[str]:
        return set()

    async def _bundles(uid: str) -> skills_app._BundleState:
        return skills_app._BundleState(owners={}, disabled=frozenset())

    for target, name, effect in (
        (sharing, "require_workspace_access", _access),
        (skills_app, "withheld_skills", _nothing_withheld),
        (skills_app, "get_disabled_builtin_skills", _empty_set),
        (skills_app, "get_skill_command_overrides", _empty_map),
        (skills_app, "_bundle_state", _bundles),
        (skills_app, "list_workspace_skill_disables", _no_ws_disables),
        (skills_app, "list_user_skills", _no_rows),
        (skills_app, "list_enabled_user_skills", _no_rows),
        (skills_app, "get_user_skill", _none),
    ):
        monkeypatch.setattr(
            target, name, create_autospec(getattr(target, name), side_effect=effect)
        )

    listing = await skills_app.get_skills(
        user_id=VISITOR, include_disabled=False, workspace_id=WORKSPACE, all_scopes=False
    )
    assert (SKILL in {s.name for s in listing["skills"]}) is visitor_on

    if visitor_on:
        folder = await skills_app._skill_folder(VISITOR, SKILL, WORKSPACE)
        assert "SKILL.md" in folder.files
    else:
        with pytest.raises(HTTPException) as refused:
            await skills_app._skill_folder(VISITOR, SKILL, WORKSPACE)
        assert refused.value.status_code == 404

    assert (SKILL in await skills_off_for_reader(VISITOR)) is not visitor_on

    # Every flags read was the visitor's.
    assert _called_with(flags) == [VISITOR, VISITOR, VISITOR]
