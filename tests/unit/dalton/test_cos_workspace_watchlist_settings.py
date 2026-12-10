"""Chief of Staff tools for watchlist columns / header presets, workspace pinning,
auto-filing and team memory (PIPELINE 三-33).

Each write goes through the same service function or route handler the web
page calls; auto-filing and team memory wait for one confirmation card.
"""

from __future__ import annotations

import contextlib
import json
from typing import Any, Self
from unittest.mock import create_autospec

import pytest
from fastapi import HTTPException

import src.dalton.app.router as dalton_router
import src.dalton.tools.watchlist_tools as wl_tools_mod
import src.dalton.tools.workspace_switch_tools as ws_tools_mod
import src.server.app.workspaces as ws_app
import src.server.database.pool as db_pool
import src.server.database.shared_workspaces as shared_ws_db
import src.server.database.workspace as ws_db
import src.server.services.shared_workspaces.access as access_mod
from src.dalton.capabilities import CapabilityId, effective_capabilities, has_capability
from src.dalton.tools import DALTON_TOOL_REGISTRY
from src.dalton.watchlist.custom_columns import (
    CustomColumnValidationError,
    delete_custom_column,
    list_custom_columns,
    update_custom_column,
)
from src.dalton.watchlist.views import (
    create_watchlist_view,
    delete_watchlist_view,
    list_watchlist_views,
    update_watchlist_view,
)
from src.server.models.workspace import WorkspaceResponse
from src.server.services.shared_workspaces.access import Access
from src.tools.secretary._commands import hitl_confirm as real_hitl_confirm
from src.tools.secretary._commands import puts_card
from src.tools.secretary.chief_of_staff import chief_of_staff_workspaces

#: The real function, kept for autospec after a fixture has patched it.
_REAL_GET_WORKSPACE = ws_db.get_workspace

USER = "u-1"
CFG = {"configurable": {"user_id": USER}}
WS_ID = "44444444-4444-4444-4444-444444444444"
COL = {
    "column_id": "11111111-1111-1111-1111-111111111111",
    "user_id": USER,
    "slug": "corr_tlt",
    "label": "TLT 相关性",
    "description": None,
    "format_type": "number",
    "decimals": 2,
    "formula_spec": {"kind": "const", "value": 1},
}
VIEW = {
    "view_id": "22222222-2222-2222-2222-222222222222",
    "user_id": USER,
    "name": "估值",
    "is_default": False,
    "columns": ["price", "pe_fy1"],
    "view_state": {},
}


def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "args": args, "id": "call-1", "type": "tool_call"}


def _payload(cmd: Any) -> dict[str, Any]:
    return json.loads(cmd.update["messages"][0].content)


# ---------------------------------------------------------------------------
# watchlist_manage_columns
# ---------------------------------------------------------------------------


@pytest.fixture
def wl(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    mocks = {
        "list_custom_columns": create_autospec(list_custom_columns, return_value=[COL]),
        "update_custom_column": create_autospec(
            update_custom_column, return_value={**COL, "label": "新名"}
        ),
        "delete_custom_column": create_autospec(
            delete_custom_column, return_value={"ok": True, "deleted": True, "slug": "corr_tlt"}
        ),
        "list_watchlist_views": create_autospec(list_watchlist_views, return_value=[VIEW]),
        "create_watchlist_view": create_autospec(create_watchlist_view, return_value=VIEW),
        "update_watchlist_view": create_autospec(
            update_watchlist_view, return_value={**VIEW, "columns": ["pe_fy1", "price"]}
        ),
        "delete_watchlist_view": create_autospec(
            delete_watchlist_view, return_value={"ok": True, "deleted": True}
        ),
    }
    for name, mock in mocks.items():
        monkeypatch.setattr(wl_tools_mod, name, mock)
    return mocks


async def _wl(args: dict[str, Any], config: dict[str, Any] = CFG) -> dict[str, Any]:
    tool = wl_tools_mod.build_watchlist_settings_tools()[0]
    return json.loads(await tool.ainvoke(args, config=config))


@pytest.mark.asyncio
async def test_watchlist_list_returns_columns_and_presets(wl: dict[str, Any]) -> None:
    res = await _wl({"action": "list"})
    assert res["ok"] is True
    assert res["custom_columns"][0]["slug"] == "corr_tlt"
    assert res["presets"][0]["name"] == "估值"


@pytest.mark.asyncio
async def test_watchlist_update_and_delete_column_by_slug(wl: dict[str, Any]) -> None:
    res = await _wl({"action": "update_column", "column": "custom:corr_tlt", "label": "新名"})
    assert res["ok"] is True and res["column"]["label"] == "新名"
    wl["update_custom_column"].assert_awaited_once_with(
        USER,
        COL["column_id"],
        label="新名",
        description=None,
        description_set=False,
        format_type=None,
        decimals=None,
        formula_spec=None,
    )
    res = await _wl({"action": "delete_column", "column": "corr_tlt"})
    assert res["deleted"] is True
    wl["delete_custom_column"].assert_awaited_once_with(USER, COL["column_id"])

    missing = await _wl({"action": "delete_column", "column": "nope"})
    assert missing["ok"] is False and missing["code"] == "column_not_found"


@pytest.mark.asyncio
async def test_watchlist_update_column_null_description_clears_it(wl: dict[str, Any]) -> None:
    """Like the web PATCH, an explicit null clears the description and an omitted one keeps it."""
    await _wl({"action": "update_column", "column": "corr_tlt", "description": None})
    kwargs = wl["update_custom_column"].await_args.kwargs
    assert kwargs["description"] is None and kwargs["description_set"] is True

    await _wl({"action": "update_column", "column": "corr_tlt", "description": "口径"})
    kwargs = wl["update_custom_column"].await_args.kwargs
    assert kwargs["description"] == "口径" and kwargs["description_set"] is True


@pytest.mark.asyncio
async def test_watchlist_column_validation_error_is_returned(wl: dict[str, Any]) -> None:
    wl["delete_custom_column"].side_effect = CustomColumnValidationError(
        "column_in_use", "被引用"
    )
    res = await _wl({"action": "delete_column", "column": "corr_tlt"})
    assert res == {"ok": False, "code": "column_in_use", "error": "被引用"}


@pytest.mark.asyncio
async def test_watchlist_unexpected_error_returns_generic_message(wl: dict[str, Any]) -> None:
    wl["delete_custom_column"].side_effect = RuntimeError("db host 10.0.0.5 refused")
    res = await _wl({"action": "delete_column", "column": "corr_tlt"})
    assert res == {
        "ok": False,
        "code": "watchlist_settings_error",
        "error": "修改关注列表设置失败，请稍后再试。",
    }


@pytest.mark.asyncio
async def test_watchlist_preset_create_reorder_delete(wl: dict[str, Any]) -> None:
    res = await _wl({"action": "create_preset", "name": "估值", "columns": ["price", "pe_fy1"]})
    assert res["ok"] is True
    wl["create_watchlist_view"].assert_awaited_once_with(
        USER, name="估值", columns=["price", "pe_fy1"], view_state=None, is_default=False
    )

    res = await _wl({"action": "update_preset", "preset": "估值", "columns": ["pe_fy1", "price"]})
    assert res["preset"]["columns"] == ["pe_fy1", "price"]
    wl["update_watchlist_view"].assert_awaited_once_with(
        USER,
        VIEW["view_id"],
        name=None,
        columns=["pe_fy1", "price"],
        view_state=None,
        is_default=None,
    )

    res = await _wl({"action": "delete_preset", "preset": VIEW["view_id"]})
    assert res["deleted"] is True
    wl["delete_watchlist_view"].assert_awaited_once_with(USER, VIEW["view_id"])


@pytest.mark.asyncio
async def test_watchlist_settings_refuse_company_user_and_unknown_action(
    wl: dict[str, Any],
) -> None:
    res = await _wl({"action": "list"}, config={"configurable": {}})
    assert res["code"] == "missing_user_id"
    res = await _wl({"action": "apply_preset"})
    assert res["code"] == "invalid_action"
    wl["list_custom_columns"].assert_not_awaited()


# ---------------------------------------------------------------------------
# dalton_workspace_settings
# ---------------------------------------------------------------------------


def _approve_with_token(_action_type: str, payload: dict[str, Any]) -> tuple[bool, dict]:
    return True, {"decisions": [{"type": "approve", "confirm_token": payload["confirm_token"]}]}


@pytest.fixture
def caps_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ws_tools_mod, "has_capability", create_autospec(has_capability, return_value=True)
    )


@pytest.fixture
def team_memory(monkeypatch: pytest.MonkeyPatch, caps_on: None) -> dict[str, Any]:
    mocks = {
        "get_user_settings_endpoint": create_autospec(
            dalton_router.get_user_settings_endpoint,
            return_value={"home_team_memory_enabled": False, "can_edit": True},
        ),
        "update_user_settings_endpoint": create_autospec(
            dalton_router.update_user_settings_endpoint, return_value={}
        ),
        "get_workspace_settings_endpoint": create_autospec(
            dalton_router.get_workspace_settings_endpoint,
            return_value={
                "is_home": False,
                "team_memory_enabled": True,
                "can_edit_team_memory": False,
            },
        ),
        "update_workspace_settings_endpoint": create_autospec(
            dalton_router.update_workspace_settings_endpoint, return_value={}
        ),
    }
    for name, mock in mocks.items():
        monkeypatch.setattr(dalton_router, name, mock)
    monkeypatch.setattr(
        ws_db,
        "get_workspace",
        create_autospec(
            _REAL_GET_WORKSPACE, return_value={"workspace_id": WS_ID, "user_id": USER, "name": "研究"}
        ),
    )
    return mocks


async def _ws(args: dict[str, Any]) -> Any:
    tool = ws_tools_mod.create_workspace_switch_tools()[0]
    return await tool.ainvoke(_call("dalton_workspace_settings", args), config=CFG)


@pytest.mark.asyncio
async def test_home_team_memory_confirms_then_writes(
    monkeypatch: pytest.MonkeyPatch, team_memory: dict[str, Any]
) -> None:
    decline = create_autospec(real_hitl_confirm, return_value=(False, {}))
    monkeypatch.setattr(ws_tools_mod, "hitl_confirm", decline)
    cmd = await _ws({"action": "set_team_memory", "enabled": True})
    assert "取消" in cmd.update["messages"][0].content
    team_memory["update_user_settings_endpoint"].assert_not_awaited()

    spy = create_autospec(real_hitl_confirm, side_effect=_approve_with_token)
    monkeypatch.setattr(ws_tools_mod, "hitl_confirm", spy)
    res = _payload(await _ws({"action": "set_team_memory", "enabled": True}))
    assert res["success"] is True and res["changed"] is True and res["scope"] == "home"
    assert spy.call_args.args[0] == "dalton_workspace_setting"
    body = team_memory["update_user_settings_endpoint"].await_args.args[0]
    assert body.home_team_memory_enabled is True


@pytest.mark.asyncio
async def test_team_memory_token_mismatch_does_not_write(
    monkeypatch: pytest.MonkeyPatch, team_memory: dict[str, Any]
) -> None:
    stale = create_autospec(
        real_hitl_confirm,
        return_value=(True, {"decisions": [{"type": "approve", "confirm_token": "old"}]}),
    )
    monkeypatch.setattr(ws_tools_mod, "hitl_confirm", stale)
    res = _payload(await _ws({"action": "set_team_memory", "enabled": True}))
    assert res["success"] is False
    team_memory["update_user_settings_endpoint"].assert_not_awaited()


@pytest.mark.asyncio
async def test_workspace_team_memory_follows_settings_page_permission(
    monkeypatch: pytest.MonkeyPatch, team_memory: dict[str, Any]
) -> None:
    forbid = create_autospec(real_hitl_confirm, side_effect=AssertionError("no card"))
    monkeypatch.setattr(ws_tools_mod, "hitl_confirm", forbid)
    res = _payload(
        await _ws({"action": "set_team_memory", "workspace_id": WS_ID, "enabled": False})
    )
    assert res["success"] is False and "权限" in res["error"]
    team_memory["update_workspace_settings_endpoint"].assert_not_awaited()

    team_memory["get_workspace_settings_endpoint"].return_value = {
        "is_home": False,
        "team_memory_enabled": True,
        "can_edit_team_memory": True,
    }
    res = _payload(
        await _ws({"action": "set_team_memory", "workspace_id": WS_ID, "enabled": True})
    )
    assert res == {"success": True, "changed": False, "enabled": True, "scope": f"workspace:{WS_ID}"}

    spy = create_autospec(real_hitl_confirm, side_effect=_approve_with_token)
    monkeypatch.setattr(ws_tools_mod, "hitl_confirm", spy)
    res = _payload(
        await _ws({"action": "set_team_memory", "workspace_id": WS_ID, "enabled": False})
    )
    assert res["changed"] is True
    assert spy.call_args.args[1]["args"] == {"范围": "工作区「研究」", "团队记忆": "关闭"}
    args = team_memory["update_workspace_settings_endpoint"].await_args.args
    assert args[0] == WS_ID and args[1].team_memory_enabled is False and args[2] == USER


class _FakeCursor:
    """Records the statements the auto-filing write sends."""

    def __init__(self) -> None:
        self.executed: list[tuple[str, dict[str, Any]]] = []
        self.rowcount = 1

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def execute(self, sql: str, params: dict[str, Any]) -> None:
        self.executed.append((sql, params))


class _FakeConn:
    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor

    def cursor(self) -> _FakeCursor:
        return self._cursor


@pytest.fixture
def auto_ingest(monkeypatch: pytest.MonkeyPatch, caps_on: None) -> dict[str, Any]:
    row = {
        "workspace_id": WS_ID,
        "user_id": USER,
        "name": "研究",
        "config": {"other": 1},
    }
    cursor = _FakeCursor()

    @contextlib.asynccontextmanager
    async def _connection(*_args: Any, **_kwargs: Any) -> Any:
        yield _FakeConn(cursor)

    mocks: dict[str, Any] = {
        "row": row,
        "cursor": cursor,
        "get_workspace": create_autospec(_REAL_GET_WORKSPACE, return_value=row),
        "workspace_access": create_autospec(
            access_mod.workspace_access, return_value=Access(USER)
        ),
        "update_workspace": create_autospec(ws_app.update_workspace),
    }
    monkeypatch.setattr(ws_db, "get_workspace", mocks["get_workspace"])
    monkeypatch.setattr(access_mod, "workspace_access", mocks["workspace_access"])
    monkeypatch.setattr(ws_app, "update_workspace", mocks["update_workspace"])
    monkeypatch.setattr(db_pool, "get_db_connection", _connection)
    return mocks


@pytest.mark.asyncio
async def test_auto_ingest_sets_only_its_own_key_in_one_statement(
    monkeypatch: pytest.MonkeyPatch, team_memory: dict[str, Any], auto_ingest: dict[str, Any]
) -> None:
    res = _payload(await _ws({"action": "get", "workspace_id": WS_ID}))
    assert res["auto_ingest"] is False
    assert res["team_memory"]["scope"] == f"workspace:{WS_ID}"

    monkeypatch.setattr(
        ws_tools_mod, "hitl_confirm", create_autospec(real_hitl_confirm, side_effect=_approve_with_token)
    )
    res = _payload(await _ws({"action": "set_auto_ingest", "workspace_id": WS_ID, "enabled": True}))
    assert res["changed"] is True
    # Same access check as the web's PUT, but no whole-config write: a key the
    # web saves between the read and this write is kept.
    assert auto_ingest["workspace_access"].call_args.kwargs == {"manage": True}
    auto_ingest["update_workspace"].assert_not_awaited()
    [(sql, params)] = auto_ingest["cursor"].executed
    assert params == {"on": True, "key": "dalton_auto_ingest", "id": WS_ID}
    assert "jsonb_set(COALESCE(config, '{}'::jsonb), ARRAY[%(key)s], 'true'::jsonb)" in sql
    assert "COALESCE(config, '{}'::jsonb) - %(key)s" in sql

    auto_ingest["row"]["config"] = {"other": 1, "dalton_auto_ingest": True}
    res = _payload(await _ws({"action": "set_auto_ingest", "workspace_id": WS_ID, "enabled": False}))
    assert res["changed"] is True
    assert auto_ingest["cursor"].executed[-1][1]["on"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_id", [WS_ID.upper(), f"urn:uuid:{WS_ID}"])
async def test_auto_ingest_writes_the_canonical_workspace_id(
    monkeypatch: pytest.MonkeyPatch, auto_ingest: dict[str, Any], raw_id: str
) -> None:
    monkeypatch.setattr(
        ws_tools_mod, "hitl_confirm", create_autospec(real_hitl_confirm, side_effect=_approve_with_token)
    )
    res = _payload(await _ws({"action": "set_auto_ingest", "workspace_id": raw_id, "enabled": True}))
    assert res["changed"] is True
    [(_sql, params)] = auto_ingest["cursor"].executed
    assert params["id"] == WS_ID


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace_id", [None, "Home", "home", "real-home-uuid"])
async def test_auto_ingest_refuses_home(
    monkeypatch: pytest.MonkeyPatch, auto_ingest: dict[str, Any], workspace_id: str | None
) -> None:
    auto_ingest["row"]["is_home"] = True
    forbid = create_autospec(real_hitl_confirm, side_effect=AssertionError("no card"))
    monkeypatch.setattr(ws_tools_mod, "hitl_confirm", forbid)
    args: dict[str, Any] = {"action": "set_auto_ingest", "enabled": True}
    if workspace_id is not None:
        args["workspace_id"] = workspace_id
    res = _payload(await _ws(args))
    assert res["success"] is False and "仅适用于具体工作区" in res["error"]
    assert auto_ingest["cursor"].executed == []


@pytest.mark.asyncio
async def test_auto_ingest_refusal_from_access_check_is_returned(
    monkeypatch: pytest.MonkeyPatch, auto_ingest: dict[str, Any]
) -> None:
    auto_ingest["workspace_access"].side_effect = HTTPException(status_code=403, detail="Forbidden")
    forbid = create_autospec(real_hitl_confirm, side_effect=AssertionError("no card"))
    monkeypatch.setattr(ws_tools_mod, "hitl_confirm", forbid)
    res = _payload(await _ws({"action": "set_auto_ingest", "workspace_id": WS_ID, "enabled": True}))
    assert res == {"success": False, "error": "Forbidden"}
    assert auto_ingest["cursor"].executed == []


@pytest.mark.asyncio
async def test_auto_ingest_follows_the_web_switch_capabilities(
    monkeypatch: pytest.MonkeyPatch, auto_ingest: dict[str, Any]
) -> None:
    """The web shows the switch under company_wiki or sales_notes; the research bridge alone is not enough."""
    monkeypatch.setattr(
        ws_tools_mod,
        "has_capability",
        create_autospec(has_capability, side_effect=lambda cap: cap is CapabilityId.RESEARCHDATA_BRIDGE),
    )
    res = _payload(await _ws({"action": "set_auto_ingest", "workspace_id": WS_ID, "enabled": True}))
    assert res["success"] is False and "未开启自动入库" in res["error"]

    monkeypatch.setattr(
        ws_tools_mod,
        "has_capability",
        create_autospec(has_capability, side_effect=lambda cap: cap is CapabilityId.COMPANY_WIKI),
    )
    res = _payload(await _ws({"action": "get", "workspace_id": WS_ID}))
    assert res == {"success": True, "auto_ingest": False}


def test_workspace_settings_tool_mounts_under_default_capabilities() -> None:
    """company_wiki is on by default in both forms, so the switch tool mounts in core too."""
    reg = next(r for r in DALTON_TOOL_REGISTRY if "dalton_workspace_settings" in r.tool_names)
    assert set(ws_tools_mod.AUTO_INGEST_CAPABILITIES) == {
        CapabilityId.COMPANY_WIKI,
        CapabilityId.SALES_NOTES,
    }
    assert set(ws_tools_mod.AUTO_INGEST_CAPABILITIES) <= set(reg.any_capabilities)
    assert CapabilityId.RESEARCHDATA_BRIDGE not in reg.any_capabilities
    assert CapabilityId.COMPANY_WIKI in effective_capabilities(dalton_enabled=True)


@pytest.mark.asyncio
async def test_home_string_means_home_team_memory(
    monkeypatch: pytest.MonkeyPatch, team_memory: dict[str, Any]
) -> None:
    res = _payload(await _ws({"action": "get", "workspace_id": "HOME"}))
    assert res["team_memory"]["scope"] == "home"
    team_memory["get_workspace_settings_endpoint"].assert_not_awaited()


# ---------------------------------------------------------------------------
# manage_workspaces pin / unpin, registration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_manage_workspaces_pin_goes_through_web_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resp = WorkspaceResponse.model_construct(workspace_id=WS_ID, name="研究", is_pinned=True)
    update = create_autospec(ws_app.update_workspace, return_value=resp)
    monkeypatch.setattr(ws_app, "update_workspace", update)
    monkeypatch.setattr(
        ws_db,
        "get_workspace",
        create_autospec(_REAL_GET_WORKSPACE, return_value={"workspace_id": WS_ID, "user_id": USER}),
    )
    cmd = await chief_of_staff_workspaces.ainvoke(
        _call("manage_workspaces", {"action": "pin", "workspace_id": WS_ID, "state": {}}),
        config=CFG,
    )
    assert _payload(cmd) == {
        "success": True,
        "workspace_id": WS_ID,
        "name": "研究",
        "is_pinned": True,
    }
    args = update.await_args.args
    assert args[0] == WS_ID and args[1].is_pinned is True and args[2] == USER


@pytest.mark.asyncio
async def test_manage_workspaces_refuses_to_pin_a_shared_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    update = create_autospec(ws_app.update_workspace)
    monkeypatch.setattr(ws_app, "update_workspace", update)
    monkeypatch.setattr(
        ws_db,
        "get_workspace",
        create_autospec(_REAL_GET_WORKSPACE, return_value={"workspace_id": WS_ID, "user_id": "org-holder"}),
    )
    monkeypatch.setattr(
        shared_ws_db, "is_holder", create_autospec(shared_ws_db.is_holder, return_value=True)
    )
    access = create_autospec(access_mod.workspace_access, return_value=Access(USER))
    monkeypatch.setattr(access_mod, "workspace_access", access)
    cmd = await chief_of_staff_workspaces.ainvoke(
        _call("manage_workspaces", {"action": "pin", "workspace_id": WS_ID, "state": {}}),
        config=CFG,
    )
    res = _payload(cmd)
    assert res["success"] is False and "shared workspaces are excluded" in res["error"]
    update.assert_not_awaited()

    # A shared workspace the user can't reach answers as the web's 404, not "shared".
    access.side_effect = access_mod.NoAccess(status_code=404, detail="Workspace not found")
    cmd = await chief_of_staff_workspaces.ainvoke(
        _call("manage_workspaces", {"action": "pin", "workspace_id": WS_ID, "state": {}}),
        config=CFG,
    )
    assert _payload(cmd) == {"success": False, "error": "Workspace not found"}
    update.assert_not_awaited()


def test_workspace_switch_module_imports_no_optional_connector() -> None:
    """Pin lives here, so the module loads without the sales-notes / research-bridge code."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(ws_tools_mod))
    top_level = [
        node.module
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module
    ]
    assert not any("ingest" in mod or "research" in mod for mod in top_level)


def test_new_tools_are_chief_of_staff_only_and_cards_registered() -> None:
    by_tool = {name: reg for reg in DALTON_TOOL_REGISTRY for name in reg.tool_names}
    for name in ("watchlist_manage_columns", "dalton_workspace_settings"):
        assert by_tool[name].roles == frozenset({"chief_of_staff"})
    assert puts_card("dalton_workspace_settings", {"action": "set_team_memory"})
    assert puts_card("dalton_workspace_settings", {"action": "set_auto_ingest"})
    assert not puts_card("dalton_workspace_settings", {"action": "get"})
    assert not puts_card("watchlist_manage_columns", {"action": "delete_column"})
