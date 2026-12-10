"""The Chief of Staff renames, pins and archives threads, and sets the current
thread's reasoning effort and fast mode, through the web's PATCH handler."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from unittest.mock import create_autospec, patch

import pytest
from fastapi import HTTPException

from src.dalton.tools.thread_model_tools import create_thread_model_tools
from src.dalton.llm import thread_model_dalton
from src.llms.llm import ModelConfig
from src.server.app.threads import crud
from src.server.database.conversation import threads_read
from src.server.database.runs import lifecycle as tl_db
from src.server.services.llm import thread_model as thread_model_svc
from src.server.services.llm import user_models
from src.tools.secretary._commands import error_command, verify_thread_owner
from src.tools.secretary.chief_of_staff import chief_of_staff_threads

USER_ID = "usr-cos-1"
HOME_THREAD_ID = "22222222-2222-2222-2222-222222222222"
THREAD_ID = "11111111-1111-1111-1111-111111111111"
SETTINGS_MOD = "src.dalton.tools.thread_settings"


def _item(**overrides: Any):
    now = datetime.now(timezone.utc)
    row: dict[str, Any] = {
        "conversation_thread_id": THREAD_ID,
        "workspace_id": "ws-1",
        "thread_index": 0,
        "current_status": "completed",
        "title": "Thread",
        "subagents_allowed": True,
        "created_at": now,
        "updated_at": now,
    }
    row.update(overrides)
    return crud._thread_list_item(row)


async def _manage(
    args: dict, endpoint, owner_err=None, origin="user", active_run=None
) -> dict:
    with (
        patch(
            f"{SETTINGS_MOD}.verify_thread_owner",
            create_autospec(verify_thread_owner, return_value=owner_err),
        ),
        patch(f"{crud.__name__}.update_thread_endpoint", endpoint),
        patch(
            f"{tl_db.__name__}.get_active_run",
            create_autospec(tl_db.get_active_run, return_value=active_run),
        ),
    ):
        result = await chief_of_staff_threads.ainvoke(
            {
                "name": "manage_threads",
                "args": args,
                "id": "call_1",
                "type": "tool_call",
            },
            config={
                "configurable": {"user_id": USER_ID, "thread_id": HOME_THREAD_ID},
                "metadata": {"origin": origin},
            },
        )
    return json.loads(result.update["messages"][0].content)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args, sent, item",
    [
        ({"action": "rename", "title": " 新标题 "}, {"title": "新标题"}, {"title": "新标题"}),
        ({"action": "pin"}, {"is_pinned": True}, {"is_pinned": True}),
        ({"action": "unpin"}, {"is_pinned": False}, {}),
        ({"action": "archive"}, {"archived": True}, {"archived_at": datetime.now(timezone.utc)}),
        ({"action": "unarchive"}, {"archived": False}, {}),
    ],
    ids=["rename", "pin", "unpin", "archive", "unarchive"],
)
async def test_manage_threads_sends_the_web_patch_body(args, sent, item):
    endpoint = create_autospec(crud.update_thread_endpoint, return_value=_item(**item))
    payload = await _manage({**args, "thread_id": THREAD_ID}, endpoint)

    assert payload["success"] is True
    thread_id, request, user_id = endpoint.await_args.args
    assert (thread_id, user_id) == (THREAD_ID, USER_ID)
    assert request.model_fields_set == set(sent)
    assert request.model_dump(include=set(sent)) == sent
    assert payload["archived"] is (args["action"] == "archive")


@pytest.mark.asyncio
async def test_a_thread_the_user_does_not_own_is_left_unchanged():
    endpoint = create_autospec(
        crud.update_thread_endpoint, side_effect=AssertionError("no write")
    )
    denied = error_command("thread not found or not owned by user", "call_1")
    payload = await _manage(
        {"action": "archive", "thread_id": THREAD_ID}, endpoint, owner_err=denied
    )

    assert payload["success"] is False
    assert "not owned" in payload["error"]


@pytest.mark.asyncio
async def test_rename_without_a_title_is_refused_before_any_write():
    endpoint = create_autospec(
        crud.update_thread_endpoint, side_effect=AssertionError("no write")
    )
    payload = await _manage({"action": "rename", "thread_id": THREAD_ID}, endpoint)

    assert payload["success"] is False
    assert "title is required" in payload["error"]


@pytest.mark.asyncio
async def test_the_patch_handlers_refusal_reaches_the_agent():
    endpoint = create_autospec(
        crud.update_thread_endpoint,
        side_effect=HTTPException(status_code=403, detail={"message": "read only"}),
    )
    payload = await _manage({"action": "pin", "thread_id": THREAD_ID}, endpoint)

    assert payload["success"] is False
    assert payload["error"] == "read only"


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["automation", "system", "agent"])
async def test_thread_writes_are_refused_off_a_user_turn(origin):
    endpoint = create_autospec(
        crud.update_thread_endpoint, side_effect=AssertionError("no write")
    )
    payload = await _manage(
        {"action": "pin", "thread_id": THREAD_ID}, endpoint, origin=origin
    )

    assert payload["success"] is False
    assert "拒绝修改" in payload["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "thread_id, active_run",
    [(THREAD_ID, {"conversation_response_id": "run-1"}), (HOME_THREAD_ID, None)],
    ids=["running", "this-thread"],
)
async def test_a_running_thread_is_archived_from_the_web(thread_id, active_run):
    endpoint = create_autospec(
        crud.update_thread_endpoint, side_effect=AssertionError("no write")
    )
    payload = await _manage(
        {"action": "archive", "thread_id": thread_id}, endpoint, active_run=active_run
    )

    assert payload["success"] is False
    assert "网页" in payload["error"]


# --- switch_thread_model: reasoning effort and fast mode ---------------------


def _user_cfg() -> dict[str, Any]:
    return {
        "configurable": {"user_id": USER_ID, "thread_id": THREAD_ID},
        "metadata": {"origin": "user"},
    }


async def _switch(args: dict, endpoint, cfg=None, meta=None) -> str:
    switch_spy = create_autospec(
        thread_model_svc.switch_thread_model,
        side_effect=AssertionError("model unchanged"),
    )
    with (
        patch(f"{crud.__name__}.update_thread_endpoint", endpoint),
        patch("src.dalton.tools.thread_model_tools.switch_thread_model", switch_spy),
        patch.object(
            thread_model_dalton.threads_read,
            "get_thread_auth_meta",
            create_autospec(
                threads_read.get_thread_auth_meta,
                return_value=meta or {"user_id": USER_ID, "workspace_owner_id": USER_ID},
            ),
        ),
    ):
        return (
            await create_thread_model_tools()[0].ainvoke(
                {"name": "switch_thread_model", "args": args, "id": "call_1", "type": "tool_call"},
                config=cfg or _user_cfg(),
            )
        ).content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args, sent",
    [
        ({"reasoning_effort": "High"}, {"reasoning_effort": "high"}),
        ({"reasoning_effort": "default"}, {"reasoning_effort": None}),
        ({"fast_mode": True}, {"fast_mode": True}),
        (
            {"reasoning_effort": "low", "fast_mode": False},
            {"reasoning_effort": "low", "fast_mode": False},
        ),
    ],
    ids=["level", "default", "fast-on", "both"],
)
async def test_switch_thread_model_sets_effort_and_fast_mode(args, sent):
    endpoint = create_autospec(crud.update_thread_endpoint, return_value=_item())
    result = await _switch(args, endpoint)

    thread_id, request, user_id = endpoint.await_args.args
    assert (thread_id, user_id) == (THREAD_ID, USER_ID)
    assert request.model_fields_set == set(sent)
    assert request.model_dump(include=set(sent)) == sent
    assert "下一条消息起生效" in result


@pytest.mark.asyncio
async def test_unknown_effort_is_refused_before_any_write():
    endpoint = create_autospec(
        crud.update_thread_endpoint, side_effect=AssertionError("no write")
    )
    result = await _switch({"reasoning_effort": "turbo"}, endpoint)

    assert "无效" in result and "xhigh" in result


@pytest.mark.asyncio
async def test_shared_thread_tuning_refusal_reaches_the_agent():
    endpoint = create_autospec(
        crud.update_thread_endpoint,
        side_effect=HTTPException(
            status_code=403,
            detail={"type": "shared_thread_setting", "message": "chosen per message"},
        ),
    )
    result = await _switch({"fast_mode": True}, endpoint)

    assert "共享工作区" in result and "每条消息" in result


@pytest.mark.asyncio
async def test_a_refused_patch_leaves_the_model_unchanged():
    endpoint = create_autospec(
        crud.update_thread_endpoint,
        side_effect=HTTPException(status_code=422, detail="bad effort"),
    )
    result = await _switch(
        {"model": "gemini-4-neon-high-oauth", "reasoning_effort": "high"}, endpoint
    )

    assert result == "修改思考强度 / 快速模式失败：bad effort"


@pytest.mark.asyncio
async def test_initiator_in_a_shared_workspace_cannot_set_fast_mode():
    """A started the thread in a shared workspace: the thread row names A, the
    workspace names its holder. The real holder check refuses before PATCH."""
    endpoint = create_autospec(
        crud.update_thread_endpoint, side_effect=AssertionError("no write")
    )
    meta = {
        "user_id": USER_ID,
        "workspace_owner_id": "shared-00000000-0000-0000-0000-000000000001",
        "workspace_id": "ws-1",
    }
    result = await _switch({"fast_mode": True}, endpoint, meta=meta)

    assert "共享工作区" in result and "每条消息" in result


@pytest.mark.asyncio
async def test_tuning_on_a_non_user_turn_is_refused():
    endpoint = create_autospec(
        crud.update_thread_endpoint, side_effect=AssertionError("no write")
    )
    cfg = _user_cfg()
    cfg["metadata"] = {"origin": "automation"}
    result = await _switch({"fast_mode": True}, endpoint, cfg=cfg)

    assert "拒绝修改" in result


@pytest.mark.asyncio
async def test_nothing_to_change_is_refused():
    endpoint = create_autospec(
        crud.update_thread_endpoint, side_effect=AssertionError("no write")
    )
    result = await _switch({}, endpoint)

    assert "至少传入" in result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row_effort, said",
    [
        (None, "所选模型的思考强度随模型固定，未单独设置"),
        ("high", "思考强度设为 high"),
    ],
    ids=["variant-cleared", "kept"],
)
async def test_the_reply_reports_the_effort_the_switch_left(row_effort, said):
    """Switching to a built-in variant after setting the effort clears it on the
    row; the reply follows the row, not the request."""
    key = "gemini-4-neon-low-oauth"
    entries = {key: {"visible": True}}
    catalog = create_autospec(ModelConfig, instance=True)
    catalog.llm_config = entries
    catalog.get_model_config.side_effect = entries.get
    catalog.get_provider_info.return_value = {}
    catalog.listed_models.return_value = list(entries.items())
    switch = create_autospec(
        thread_model_svc.switch_thread_model,
        return_value=thread_model_svc.ThreadModelSwitchResult(
            thread={"conversation_thread_id": THREAD_ID, "reasoning_effort": row_effort},
            workspace_id="ws-1",
            previous_model="m-old",
            model=key,
            changed=True,
        ),
    )
    endpoint = create_autospec(crud.update_thread_endpoint, return_value=_item())
    tool_mod = "src.dalton.tools.thread_model_tools"
    with (
        patch(f"{crud.__name__}.update_thread_endpoint", endpoint),
        patch(f"{tool_mod}.LLMFactory.get_model_config", return_value=catalog),
        patch(
            f"{tool_mod}.user_models.get_model_preference",
            create_autospec(user_models.get_model_preference, return_value={}),
        ),
        patch(f"{tool_mod}.switch_thread_model", switch),
        patch.object(
            thread_model_dalton.threads_read,
            "get_thread_auth_meta",
            create_autospec(
                threads_read.get_thread_auth_meta,
                return_value={"user_id": USER_ID, "workspace_owner_id": USER_ID},
            ),
        ),
    ):
        result = (
            await create_thread_model_tools()[0].ainvoke(
                {
                    "name": "switch_thread_model",
                    "args": {"model": key, "reasoning_effort": "high"},
                    "id": "call_1",
                    "type": "tool_call",
                },
                config=_user_cfg(),
            )
        ).content

    assert result.startswith(said) and f"模型切换到 {key}" in result


@pytest.mark.asyncio
async def test_a_shared_thread_refusal_says_the_model_stayed():
    endpoint = create_autospec(
        crud.update_thread_endpoint, side_effect=AssertionError("no write")
    )
    meta = {
        "user_id": USER_ID,
        "workspace_owner_id": "shared-00000000-0000-0000-0000-000000000001",
        "workspace_id": "ws-1",
    }
    result = await _switch(
        {"model": "gemini-4-neon-low-oauth", "fast_mode": True}, endpoint, meta=meta
    )

    assert "共享工作区" in result and "未改动模型" in result
