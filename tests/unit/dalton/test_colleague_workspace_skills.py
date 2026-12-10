"""Colleague workspace skills listing: owner config, visitor MCP audience."""

from __future__ import annotations

from typing import Any
from unittest.mock import create_autospec

import pytest

from src.server.app import skills as skills_app

# DALTON-HOOK(wakeups): listings read the reader's feature flags; no prefs database here
pytestmark = pytest.mark.usefixtures("deployment_feature_gate")



@pytest.mark.asyncio
async def test_colleague_workspace_skills_reads_owner_config_and_filters_audience_by_visitor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Workspace skill settings follow the owner; platform MCP audience follows the visitor."""
    owner_id = "owner-1"
    visitor_id = "visitor-2"
    workspace_id = "ws-colleague"

    recorded_calls: dict[str, list[Any]] = {
        "withheld_skills": [],
        "disabled_builtins": [],
        "overrides": [],
        "bundle_state": [],
        "user_skills": [],
    }

    async def _fake_require_workspace_access(
        ws_id: str, uid: str, *, channel: str, need: str
    ) -> dict[str, Any]:
        assert ws_id == workspace_id
        assert uid == visitor_id
        assert need == "read"
        return {"workspace_id": ws_id, "user_id": owner_id}

    async def _fake_withheld_skills(uid: str | None) -> frozenset[str]:
        recorded_calls["withheld_skills"].append(uid)
        if uid == visitor_id:
            return frozenset({"internal-only-skill"})
        return frozenset()

    async def _fake_disabled_builtins(uid: str) -> set[str]:
        recorded_calls["disabled_builtins"].append(uid)
        return {"owner-disabled-skill"} if uid == owner_id else set()

    async def _fake_overrides(uid: str) -> dict[str, str]:
        recorded_calls["overrides"].append(uid)
        return {"shared-platform-skill": "owner-cmd"} if uid == owner_id else {}

    async def _fake_bundle_state(uid: str) -> skills_app._BundleState:
        recorded_calls["bundle_state"].append(uid)
        return skills_app._BundleState(owners={}, disabled=frozenset())

    async def _fake_ws_disables(ws_id: str) -> set[str]:
        assert ws_id == workspace_id
        return set()

    async def _fake_list_user_skills(uid: str, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        recorded_calls["user_skills"].append((uid, workspace_id))
        if uid == owner_id and workspace_id is None:
            return [
                {
                    "name": "owner-custom-skill",
                    "description": "Owner skill",
                    "command": None,
                    "enabled": True,
                    "confirmed": True,
                    "plugin_id": None,
                    "plugin_name": None,
                    "plugin_enabled": None,
                    "workspace_id": None,
                }
            ]
        return []

    async def _fake_list_enabled_user_skills(uid: str) -> list[dict[str, Any]]:
        return await _fake_list_user_skills(uid, workspace_id=None)

    platform_entries = [
        {"name": "shared-platform-skill", "description": "Visible to all", "command": None, "tool_count": 0},
        {"name": "internal-only-skill", "description": "Withheld from visitor", "command": None, "tool_count": 0},
        {"name": "owner-disabled-skill", "description": "Disabled by owner", "command": None, "tool_count": 0},
    ]

    from src.dalton import sharing

    monkeypatch.setattr(
        sharing,
        "require_workspace_access",
        create_autospec(sharing.require_workspace_access, side_effect=_fake_require_workspace_access),
    )
    monkeypatch.setattr(skills_app, "withheld_skills", create_autospec(skills_app.withheld_skills, side_effect=_fake_withheld_skills))
    monkeypatch.setattr(
        skills_app,
        "list_skills",
        create_autospec(skills_app.list_skills, side_effect=lambda *a, **k: list(platform_entries)),
    )
    monkeypatch.setattr(skills_app, "get_disabled_builtin_skills", create_autospec(skills_app.get_disabled_builtin_skills, side_effect=_fake_disabled_builtins))
    monkeypatch.setattr(skills_app, "get_skill_command_overrides", create_autospec(skills_app.get_skill_command_overrides, side_effect=_fake_overrides))
    monkeypatch.setattr(skills_app, "_bundle_state", create_autospec(skills_app._bundle_state, side_effect=_fake_bundle_state))
    monkeypatch.setattr(skills_app, "list_workspace_skill_disables", create_autospec(skills_app.list_workspace_skill_disables, side_effect=_fake_ws_disables))
    monkeypatch.setattr(skills_app, "list_user_skills", create_autospec(skills_app.list_user_skills, side_effect=_fake_list_user_skills))
    monkeypatch.setattr(skills_app, "list_enabled_user_skills", create_autospec(skills_app.list_enabled_user_skills, side_effect=_fake_list_enabled_user_skills))

    # 1. Enabled-only listing: visitor audience hides internal-only-skill; owner disables hide owner-disabled-skill
    enabled_res = await skills_app.get_skills(
        user_id=visitor_id,
        include_disabled=False,
        workspace_id=workspace_id,
        all_scopes=False,
    )
    enabled_by_name = {s.name: s for s in enabled_res["skills"]}
    assert set(enabled_by_name) == {"shared-platform-skill", "owner-custom-skill"}
    assert enabled_by_name["shared-platform-skill"].command == "owner-cmd"

    # 2. Management view (include_disabled=True): still hides visitor-withheld skill, shows owner-disabled skill
    all_res = await skills_app.get_skills(
        user_id=visitor_id,
        include_disabled=True,
        workspace_id=workspace_id,
        all_scopes=False,
    )
    all_by_name = {s.name: s for s in all_res["skills"]}
    assert "internal-only-skill" not in all_by_name
    assert set(all_by_name) == {
        "shared-platform-skill",
        "owner-disabled-skill",
        "owner-custom-skill",
    }
    assert all_by_name["owner-disabled-skill"].enabled is False
    assert all_by_name["owner-disabled-skill"].disabled_scope == "user"

    # Verify exact identity split: audience checked with visitor_id, settings read with owner_id
    assert recorded_calls["withheld_skills"] == [visitor_id, visitor_id]
    assert recorded_calls["disabled_builtins"] == [owner_id, owner_id]
    assert recorded_calls["overrides"] == [owner_id, owner_id]
    assert recorded_calls["bundle_state"] == [owner_id, owner_id]
    assert all(uid == owner_id for uid, _ws in recorded_calls["user_skills"])
