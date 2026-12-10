"""`dalton_notify_settings` switches and personal-target management.

Covers ``set_enabled`` (master switch and one task), ``remove_personal_target``
and ``rename_target``: each writes through the same preference validator the
settings page uses after one confirmation card, and changes outside the
caller's own pushes are refused before any card is shown.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import create_autospec

import pytest

import src.dalton.access_tiers as access_tiers_mod
import src.dalton.tools.notify_tools as notify_tools_mod
from src.dalton.access_tiers import get_user_tier
from src.dalton.notify.dispatch import resolve_automation_notify_state
from src.dalton.tools.notify_tools import create_notify_tools
from src.server.database import automation as auto_db
from src.tools.secretary._commands import hitl_confirm as real_hitl_confirm
from src.tools.secretary._commands import puts_card
from tests.unit.dalton.test_notify_chat_routes import (
    _approve_hitl_confirm,
    _mock_locked_prefs_db,
    _notify_tool_call,
)

CFG = {"configurable": {"user_id": "u-member"}}
ME = "feishu:user:ou_me_1"
OTHER = "discord:user:123456789"


def _payload(cmd: Any) -> dict[str, Any]:
    return json.loads(cmd.update["messages"][0].content)


@pytest.fixture
def prefs(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    monkeypatch.setattr(
        access_tiers_mod,
        "get_user_tier",
        create_autospec(get_user_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        auto_db,
        "list_all_automations",
        create_autospec(
            auto_db.list_all_automations,
            return_value=[{"automation_id": "a-1", "name": "my-weekly-review"}],
        ),
    )
    stored: dict[str, Any] = {
        "model_preference": {
            "dalton_notify_enabled": False,
            "dalton_notify_targets": [ME, OTHER],
            "dalton_notify_target_labels": {ME: "我本人", OTHER: "备用号"},
            "dalton_notify_overrides": {},
            "dalton_notify_routes": {"automation:a-1": [ME, OTHER]},
        },
        "other_preference": {},
    }
    upserted: list[dict[str, Any]] = []
    _mock_locked_prefs_db(monkeypatch, stored, upserted)
    return stored, upserted


def _approve(monkeypatch: pytest.MonkeyPatch) -> Any:
    spy = create_autospec(real_hitl_confirm, side_effect=_approve_hitl_confirm)
    monkeypatch.setattr(notify_tools_mod, "hitl_confirm", spy)
    return spy


def _forbid_confirm(monkeypatch: pytest.MonkeyPatch) -> Any:
    spy = create_autospec(
        real_hitl_confirm,
        side_effect=AssertionError("no confirmation card for a refused change"),
    )
    monkeypatch.setattr(notify_tools_mod, "hitl_confirm", spy)
    return spy


@pytest.mark.asyncio
async def test_set_enabled_master_switch_confirms_then_writes(
    monkeypatch: pytest.MonkeyPatch, prefs: Any
) -> None:
    stored, upserted = prefs
    tool = create_notify_tools()[0]

    decline = create_autospec(real_hitl_confirm, return_value=(False, None))
    monkeypatch.setattr(notify_tools_mod, "hitl_confirm", decline)
    cmd = await tool.ainvoke(
        _notify_tool_call({"action": "set_enabled", "enabled": True}), config=CFG
    )
    assert "取消" in cmd.update["messages"][0].content
    assert upserted == []

    spy = _approve(monkeypatch)
    res = _payload(
        await tool.ainvoke(
            _notify_tool_call({"action": "set_enabled", "enabled": True}), config=CFG
        )
    )
    assert res["success"] is True
    assert res["notify_enabled"] is True
    assert upserted == [{"dalton_notify_enabled": True}]
    assert stored["model_preference"]["dalton_notify_enabled"] is True
    assert spy.call_args.args[0] == "dalton_notify_update"
    assert spy.call_args.args[1]["args"] == {"自动推送总开关": "打开"}


@pytest.mark.asyncio
async def test_set_enabled_single_task_writes_override(
    monkeypatch: pytest.MonkeyPatch, prefs: Any
) -> None:
    stored, upserted = prefs
    _approve(monkeypatch)
    tool = create_notify_tools()[0]

    res = _payload(
        await tool.ainvoke(
            _notify_tool_call(
                {"action": "set_enabled", "automation": "my-weekly-review", "enabled": False}
            ),
            config=CFG,
        )
    )
    assert res["success"] is True
    assert res["route_key"] == "automation:a-1"
    assert res["task_switch_enabled"] is False
    assert upserted == [{"dalton_notify_overrides": {"automation:a-1": False}}]
    assert "dalton_notify_enabled" not in upserted[0]

    # Turning a task on while the master switch is off says how to open it.
    res_on = _payload(
        await tool.ainvoke(
            _notify_tool_call({"action": "set_enabled", "automation": "a-1", "enabled": True}),
            config=CFG,
        )
    )
    assert res_on["success"] is True
    assert res_on["note"] == notify_tools_mod.MASTER_SWITCH_OFF_NOTE
    assert stored["model_preference"]["dalton_notify_overrides"] == {"automation:a-1": True}


@pytest.mark.asyncio
async def test_set_enabled_task_key_matches_the_settings_page(
    monkeypatch: pytest.MonkeyPatch, prefs: Any
) -> None:
    stored, upserted = prefs
    data_row = {
        "automation_id": "a-7",
        "name": "nightly-data-pull",
        "metadata": {"dalton_kind": "data_task"},
    }
    plain_row = {"automation_id": "a-8", "name": "my-daily-notes"}
    # The fixture already replaced the lister with an autospec double.
    auto_db.list_all_automations.return_value = [data_row, plain_row]
    _approve(monkeypatch)
    tool = create_notify_tools()[0]

    # A data task writes its name, and the dispatcher reads it back as off.
    res = _payload(
        await tool.ainvoke(
            _notify_tool_call(
                {"action": "set_enabled", "automation": "a-7", "enabled": False}
            ),
            config=CFG,
        )
    )
    assert res["success"] is True
    assert upserted[-1] == {"dalton_notify_overrides": {"nightly-data-pull": False}}
    overrides = stored["model_preference"]["dalton_notify_overrides"]
    category, enabled, source = resolve_automation_notify_state(data_row, overrides)
    assert (category, enabled, source) == ("data_task", False, "task")

    # An ordinary task with an id writes automation:<id>.
    res_plain = _payload(
        await tool.ainvoke(
            _notify_tool_call(
                {"action": "set_enabled", "automation": "my-daily-notes", "enabled": False}
            ),
            config=CFG,
        )
    )
    assert res_plain["success"] is True
    assert upserted[-1] == {"dalton_notify_overrides": {"automation:a-8": False}}


def test_every_confirming_action_is_registered_as_a_card() -> None:
    for action in (
        "set_enabled",
        "set_route",
        "add_personal_target",
        "remove_personal_target",
        "rename_target",
        "test",
    ):
        assert puts_card("dalton_notify_settings", {"action": action}) is True
    assert puts_card("dalton_notify_settings", {"action": "list"}) is False


@pytest.mark.asyncio
async def test_set_enabled_refuses_tasks_the_caller_does_not_own(
    monkeypatch: pytest.MonkeyPatch, prefs: Any
) -> None:
    _, upserted = prefs
    confirm = _forbid_confirm(monkeypatch)
    tool = create_notify_tools()[0]

    res = _payload(
        await tool.ainvoke(
            _notify_tool_call(
                {"action": "set_enabled", "automation": "company-daily-brief", "enabled": False}
            ),
            config=CFG,
        )
    )
    assert res["success"] is False
    assert "不存在或不属于当前用户" in res["error"]
    assert "dalton_company_tasks" in res["error"]

    res_missing = _payload(
        await tool.ainvoke(_notify_tool_call({"action": "set_enabled"}), config=CFG)
    )
    assert res_missing["success"] is False
    confirm.assert_not_called()
    assert upserted == []


@pytest.mark.asyncio
async def test_remove_personal_target_by_label_updates_default_list(
    monkeypatch: pytest.MonkeyPatch, prefs: Any
) -> None:
    stored, upserted = prefs
    spy = _approve(monkeypatch)
    tool = create_notify_tools()[0]

    res = _payload(
        await tool.ainvoke(
            _notify_tool_call({"action": "remove_personal_target", "target": "备用号"}),
            config=CFG,
        )
    )
    assert res["success"] is True
    assert res["target"] == OTHER
    assert res["personal_targets"] == [ME]
    assert upserted[0]["dalton_notify_targets"] == [ME]
    mp = stored["model_preference"]
    assert mp["dalton_notify_targets"] == [ME]
    # Same as the settings page: a task's own route keeps its targets.
    assert mp["dalton_notify_routes"]["automation:a-1"] == [ME, OTHER]
    assert spy.call_args.args[0] == "dalton_notify_update"


@pytest.mark.asyncio
async def test_rename_target_sets_and_clears_label(
    monkeypatch: pytest.MonkeyPatch, prefs: Any
) -> None:
    stored, upserted = prefs
    _approve(monkeypatch)
    tool = create_notify_tools()[0]

    res = _payload(
        await tool.ainvoke(
            _notify_tool_call({"action": "rename_target", "target": ME, "label": "工作号"}),
            config=CFG,
        )
    )
    assert res["success"] is True
    assert res["label"] == "工作号"
    assert upserted[-1] == {"dalton_notify_target_labels": {ME: "工作号"}}
    assert stored["model_preference"]["dalton_notify_target_labels"][ME] == "工作号"

    res_clear = _payload(
        await tool.ainvoke(
            _notify_tool_call({"action": "rename_target", "target": "工作号", "label": ""}),
            config=CFG,
        )
    )
    assert res_clear["success"] is True
    assert res_clear["label"] is None
    assert ME not in stored["model_preference"]["dalton_notify_target_labels"]


@pytest.mark.asyncio
async def test_remove_and_rename_refuse_targets_outside_the_callers_list(
    monkeypatch: pytest.MonkeyPatch, prefs: Any
) -> None:
    _, upserted = prefs
    confirm = _forbid_confirm(monkeypatch)
    tool = create_notify_tools()[0]

    for args in (
        {"action": "remove_personal_target", "target": "feishu:user:ou_someone_else"},
        {"action": "remove_personal_target", "target": "feishu:chat:oc_team"},
        {"action": "rename_target", "target": "feishu:user:ou_someone_else", "label": "x"},
        {"action": "rename_target"},
    ):
        res = _payload(await tool.ainvoke(_notify_tool_call(args), config=CFG))
        assert res["success"] is False, args
    confirm.assert_not_called()
    assert upserted == []


@pytest.mark.asyncio
async def test_new_actions_refuse_external_members(
    monkeypatch: pytest.MonkeyPatch, prefs: Any
) -> None:
    _, upserted = prefs
    monkeypatch.setattr(
        access_tiers_mod,
        "get_user_tier",
        create_autospec(get_user_tier, return_value="external"),
    )
    confirm = _forbid_confirm(monkeypatch)
    tool = create_notify_tools()[0]

    for args in (
        {"action": "set_enabled", "enabled": True},
        {"action": "set_enabled", "automation": "a-1", "enabled": False},
        {"action": "remove_personal_target", "target": ME},
        {"action": "rename_target", "target": ME, "label": "x"},
    ):
        res = _payload(await tool.ainvoke(_notify_tool_call(args), config=CFG))
        assert res["success"] is False
        assert "外部成员" in res["error"]
    confirm.assert_not_called()
    assert upserted == []


@pytest.mark.asyncio
async def test_mismatched_confirm_token_skips_the_write(
    monkeypatch: pytest.MonkeyPatch, prefs: Any
) -> None:
    _, upserted = prefs

    def _bad_token(action_type: str, payload: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        _ = (action_type, payload)
        return True, {"decisions": [{"type": "approve", "confirm_token": "stale"}]}

    monkeypatch.setattr(
        notify_tools_mod,
        "hitl_confirm",
        create_autospec(real_hitl_confirm, side_effect=_bad_token),
    )
    tool = create_notify_tools()[0]
    for args in (
        {"action": "set_enabled", "enabled": True},
        {"action": "set_enabled", "automation": "a-1", "enabled": False},
        {"action": "remove_personal_target", "target": ME},
        {"action": "rename_target", "target": ME, "label": "x"},
    ):
        res = _payload(await tool.ainvoke(_notify_tool_call(args), config=CFG))
        assert res["success"] is False, args
    assert upserted == []
