"""`switch_thread_model(action="set_account_default")`: the research director
changes the account default model, Background model, reasoning effort and
search engine after one confirmation card, through the Settings page's own
handler and validator."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec, patch

import pytest
from fastapi import HTTPException
from langchain_core.messages import HumanMessage

import src.server.app.users as users_app
import src.server.database.user as user_db
from src.dalton.channel_action_tokens import NOTIFY_CONFIRM_TOKEN_ACTIONS
from src.dalton.llm import account_defaults
from src.dalton.llm.account_defaults import validate_account_defaults
from src.dalton.llm.thread_model_dalton import (
    continued_run_of,
    refuse_shared_workspace_thread,
    resolve_retried_turn_origin,
)
from src.dalton.tools import thread_model_tools as tool_mod
from src.dalton.tools.thread_model_tools import (
    ACCOUNT_DEFAULTS_ACTION_TYPE,
    create_thread_model_tools,
)
from src.dalton.turn_origin import TURN_SENDER_TOKEN_KEY, is_user_started_turn
from src.llms.llm import ModelConfig
from src.tools.secretary._commands import hitl_confirm as real_hitl_confirm
from src.tools.secretary._commands import puts_card
from src.tools.web.manifest import CAPABILITY_SEARCH, providers_with_capability

USER_ID = "usr-defaults-1"
CATALOG = {
    "model-a": {"display_name": "Model A", "visible": True, "provider": "p"},
    "model-b": {"display_name": "Model B", "visible": True, "provider": "p"},
}
ROW = {
    "model_preference": {"preferred_model": "model-a", "reasoning_effort": "low"},
    "other_preference": {},
}


def _catalog() -> ModelConfig:
    mc = create_autospec(ModelConfig, instance=True)
    mc.llm_config = CATALOG
    mc.get_model_config.side_effect = CATALOG.get
    mc.get_provider_info.return_value = {}
    mc.listed_models.return_value = list(CATALOG.items())
    return mc


THREAD_ID = "11111111-1111-1111-1111-111111111111"


def _config(
    origin: str = "user", thread_id: str | None = None, extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    configurable = {"user_id": USER_ID, **(extra or {})}
    if thread_id:
        configurable["thread_id"] = thread_id
    return {"configurable": configurable, "metadata": {"origin": origin}}


def _approve(_type: str, payload: dict[str, Any]) -> tuple[bool, dict]:
    return True, {"decisions": [{"type": "approve", "confirm_token": payload["confirm_token"]}]}


async def _run(
    args: dict[str, Any],
    *,
    confirm,
    row=ROW,
    origin: str = "user",
    thread_id: str | None = None,
    shared: bool = False,
    call_id: str = "call-1",
    extra: dict[str, Any] | None = None,
    write_error: HTTPException | None = None,
):
    tool = create_thread_model_tools()[0]
    refuse = create_autospec(
        refuse_shared_workspace_thread,
        side_effect=HTTPException(
            status_code=403, detail={"type": "shared_thread_setting", "message": "shared"}
        )
        if shared
        else None,
        return_value=None,
    )
    write = create_autospec(
        users_app.update_preferences,
        return_value=SimpleNamespace(threads_reassigned=0),
        side_effect=write_error,
    )
    with (
        patch(f"{tool_mod.__name__}.LLMFactory.get_model_config", return_value=_catalog()),
        patch(
            f"{tool_mod.__name__}._is_runtime_enabled",
            create_autospec(tool_mod._is_runtime_enabled, return_value=True),
        ),
        patch.object(
            user_db,
            "get_user_preferences",
            create_autospec(user_db.get_user_preferences, return_value=row),
        ),
        patch.object(tool_mod, "hitl_confirm", confirm),
        patch.object(users_app, "update_preferences", write),
        patch.object(tool_mod, "refuse_shared_workspace_thread", refuse),
    ):
        message = await tool.ainvoke(
            {"name": "switch_thread_model", "args": args, "id": call_id, "type": "tool_call"},
            config=_config(origin, thread_id, extra),
        )
    return message.content, write


@pytest.mark.asyncio
async def test_card_shows_before_and_after_then_writes_through_the_settings_handler() -> None:
    engine = next(iter(providers_with_capability(CAPABILITY_SEARCH)))
    confirm = create_autospec(real_hitl_confirm, side_effect=_approve)
    text, write = await _run(
        {
            "action": "set_account_default",
            "model": "Model B",
            "reasoning_effort": "default",
            "search_engine": engine,
        },
        confirm=confirm,
    )

    assert "账户默认设置已更新" in text
    action_type, payload = confirm.call_args.args
    assert action_type == ACCOUNT_DEFAULTS_ACTION_TYPE
    assert payload["tool_call_id"] == "call-1"
    assert payload["args"]["默认模型"] == "Model A (model-a) → Model B (model-b)"
    assert payload["args"]["默认思考强度"] == "low → 清除账户默认值（按模型保存的设置仍优先）"
    assert "默认搜索引擎" in payload["args"]
    body = write.await_args.args[0]
    assert write.await_args.args[1] == USER_ID
    assert body.model_preference.model_dump(exclude_unset=True) == {
        "preferred_model": "model-b",
        "reasoning_effort": None,
    }
    assert body.other_preference.model_dump(exclude_unset=True) == {"search_provider": engine}


@pytest.mark.asyncio
async def test_declined_or_stale_card_writes_nothing() -> None:
    decline = create_autospec(real_hitl_confirm, return_value=(False, {}))
    text, write = await _run(
        {"action": "set_account_default", "background_model": "model-b"}, confirm=decline
    )
    assert "取消" in text
    write.assert_not_awaited()

    stale = create_autospec(
        real_hitl_confirm,
        return_value=(True, {"decisions": [{"type": "approve", "confirm_token": "old"}]}),
    )
    text, write = await _run(
        {"action": "set_account_default", "background_model": "model-b"}, confirm=stale
    )
    assert "确认校验未通过" in text
    write.assert_not_awaited()


@pytest.mark.asyncio
async def test_bad_values_are_refused_before_any_card() -> None:
    confirm = create_autospec(real_hitl_confirm, side_effect=AssertionError("no card"))
    for args, said in (
        ({"search_engine": "no-such-engine"}, "搜索引擎"),
        ({"reasoning_effort": "turbo"}, "思考强度"),
        ({"model": "no-such-model"}, "未找到模型"),
        ({"fast_mode": True}, "fast_mode"),
        ({}, "至少传入"),
    ):
        text, write = await _run({"action": "set_account_default", **args}, confirm=confirm)
        assert said in text
        write.assert_not_awaited()

    text, _ = await _run({"model": "model-b", "search_engine": "x"}, confirm=confirm)
    assert "set_account_default" in text


@pytest.mark.asyncio
async def test_unchanged_values_put_no_card() -> None:
    confirm = create_autospec(real_hitl_confirm, side_effect=AssertionError("no card"))
    text, write = await _run(
        {"action": "set_account_default", "model": "model-a", "reasoning_effort": "low"},
        confirm=confirm,
    )
    assert "无需修改" in text
    write.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_route_validator_refusal_reaches_the_user_before_a_card() -> None:
    confirm = create_autospec(real_hitl_confirm, side_effect=AssertionError("no card"))
    refuse = create_autospec(
        validate_account_defaults,
        side_effect=HTTPException(status_code=400, detail="search_provider must be one of []"),
    )
    with patch.object(account_defaults, "validate_account_defaults", refuse):
        text, write = await _run(
            {"action": "set_account_default", "model": "model-b"}, confirm=confirm
        )
    assert "search_provider must be one of" in text
    assert refuse.call_args.args[0] == {"preferred_model": "model-b"}
    write.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_turn_the_user_did_not_start_is_refused() -> None:
    confirm = create_autospec(real_hitl_confirm, side_effect=AssertionError("no card"))
    text, write = await _run(
        {"action": "set_account_default", "model": "model-b"}, confirm=confirm, origin="system"
    )
    assert text.startswith("拒绝修改")
    write.assert_not_awaited()


def test_validator_refuses_what_the_route_refuses() -> None:
    with pytest.raises(HTTPException) as exc:
        validate_account_defaults(None, {"search_provider": "no-such-engine"})
    assert exc.value.status_code == 400 and "search_provider" in exc.value.detail
    with pytest.raises(HTTPException) as exc:
        validate_account_defaults({"reasoning_effort": "turbo"}, None)
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        validate_account_defaults({"background_follows": "nobody"}, None)
    assert "background_follows" in exc.value.detail
    validate_account_defaults({"preferred_model": "model-b", "reasoning_effort": None}, None)


def test_card_is_registered_on_every_surface() -> None:
    assert puts_card("switch_thread_model", {"action": "set_account_default"})
    assert not puts_card("switch_thread_model", {"model": "model-b"})
    assert ACCOUNT_DEFAULTS_ACTION_TYPE in NOTIFY_CONFIRM_TOKEN_ACTIONS


@pytest.mark.asyncio
async def test_an_old_cards_token_does_not_approve_a_new_card() -> None:
    first = create_autospec(real_hitl_confirm, return_value=(False, {}))
    await _run({"action": "set_account_default", "model": "model-b"}, confirm=first, call_id="call-old")
    old_token = first.call_args.args[1]["confirm_token"]

    replay = create_autospec(
        real_hitl_confirm,
        return_value=(True, {"decisions": [{"type": "approve", "confirm_token": old_token}]}),
    )
    text, write = await _run(
        {"action": "set_account_default", "model": "model-b"}, confirm=replay, call_id="call-new"
    )
    assert replay.call_args.args[1]["confirm_token"] != old_token
    assert "确认校验未通过" in text
    write.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope, apply_to, said",
    [
        ("existing_threads", "existing_threads", "一并改用新模型"),
        ("ask", "new_threads", "跟随账户默认的对话改用新默认模型"),
        (None, "new_threads", "跟随账户默认的对话改用新默认模型"),
    ],
)
async def test_the_cards_existing_threads_answer_is_what_gets_written(
    scope: str | None, apply_to: str, said: str
) -> None:
    row = {
        "model_preference": {**ROW["model_preference"], "default_model_scope": scope},
        "other_preference": {},
    }
    confirm = create_autospec(real_hitl_confirm, side_effect=_approve)
    _text, write = await _run(
        {"action": "set_account_default", "model": "model-b"}, confirm=confirm, row=row
    )
    assert said in confirm.call_args.args[1]["args"]["现有对话"]
    assert write.await_args.args[0].apply_default_to == apply_to

    # The same values under the other scope give a different token.
    other_row = {
        "model_preference": {
            **ROW["model_preference"],
            "default_model_scope": "new_threads" if scope == "existing_threads" else "existing_threads",
        },
        "other_preference": {},
    }
    other = create_autospec(real_hitl_confirm, return_value=(False, {}))
    await _run({"action": "set_account_default", "model": "model-b"}, confirm=other, row=other_row)
    assert other.call_args.args[1]["confirm_token"] != confirm.call_args.args[1]["confirm_token"]


@pytest.mark.asyncio
async def test_a_shared_workspace_thread_is_refused() -> None:
    confirm = create_autospec(real_hitl_confirm, side_effect=AssertionError("no card"))
    text, write = await _run(
        {"action": "set_account_default", "model": "model-b"},
        confirm=confirm,
        thread_id=THREAD_ID,
        shared=True,
    )
    assert text == "修改失败：账户默认设置请在自己的 Home 对话或「设置」页面修改。"
    write.assert_not_awaited()

    approve = create_autospec(real_hitl_confirm, side_effect=_approve)
    text, write = await _run(
        {"action": "set_account_default", "model": "model-b"}, confirm=approve, thread_id=THREAD_ID
    )
    assert "账户默认设置已更新" in text


@pytest.mark.asyncio
async def test_background_model_refuses_claude_code_and_stops_following() -> None:
    confirm = create_autospec(real_hitl_confirm, side_effect=AssertionError("no card"))
    with patch.object(
        tool_mod,
        "is_claude_code_model",
        create_autospec(tool_mod.is_claude_code_model, side_effect=lambda m: m == "model-b"),
    ):
        text, write = await _run(
            {"action": "set_account_default", "background_model": "model-b"}, confirm=confirm
        )
    assert "后台模型" in text and "Claude Code" in text
    write.assert_not_awaited()

    approve = create_autospec(real_hitl_confirm, side_effect=_approve)
    _text, write = await _run(
        {"action": "set_account_default", "background_model": "model-b"}, confirm=approve
    )
    assert write.await_args.args[0].model_preference.model_dump(exclude_unset=True) == {
        "preferred_background_model": "model-b",
        "background_follows": None,
    }
    # Unset Background follows the default model, and the card says so.
    assert approve.call_args.args[1]["args"]["后台模型"].startswith(
        "未设置（跟随默认模型 Model A (model-a)） → "
    )


@pytest.mark.asyncio
async def test_a_steer_into_a_turn_the_user_did_not_start_is_not_enough() -> None:
    steer = HumanMessage(
        content="把默认模型改成 Model B",
        additional_kwargs={"lc_source": "steering", "steering_delivered": {"count": 1}},
    )
    # The thread switch accepts the steer; the account change does not.
    assert tool_mod._is_direct_user_turn(_config("system"), [steer])
    confirm = create_autospec(real_hitl_confirm, side_effect=AssertionError("no card"))
    text, write = await _run(
        {"action": "set_account_default", "model": "model-b", "state": {"messages": [steer]}},
        confirm=confirm,
        origin="system",
    )
    assert text.startswith("拒绝修改") and "插话" in text
    write.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_default_changed_elsewhere_before_the_click_writes_nothing() -> None:
    """The card showed A → B; the default became C in Settings before the
    click, so the resumed call reads C and the old card's token no longer
    matches: nothing moves the C threads to B."""
    scope = {"default_model_scope": "existing_threads"}
    row_a = {"model_preference": {"preferred_model": "model-a", **scope}, "other_preference": {}}
    shown = create_autospec(real_hitl_confirm, return_value=(False, {}))
    await _run({"action": "set_account_default", "model": "model-b"}, confirm=shown, row=row_a)
    old_token = shown.call_args.args[1]["confirm_token"]

    row_c = {"model_preference": {"preferred_model": "model-c", **scope}, "other_preference": {}}
    resumed = create_autospec(
        real_hitl_confirm,
        return_value=(True, {"decisions": [{"type": "approve", "confirm_token": old_token}]}),
    )
    with patch.dict(CATALOG, {"model-c": {"display_name": "Model C", "visible": True, "provider": "p"}}):
        text, write = await _run(
            {"action": "set_account_default", "model": "model-b"}, confirm=resumed, row=row_c
        )
    assert "确认校验未通过" in text
    write.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_followed_background_default_changed_before_the_click_writes_nothing() -> None:
    """The card showed 「跟随默认模型 A → B」 for the Background model; the
    default became C before the click, so the old card no longer matches."""
    row_a = {"model_preference": {"preferred_model": "model-a"}, "other_preference": {}}
    shown = create_autospec(real_hitl_confirm, return_value=(False, {}))
    await _run(
        {"action": "set_account_default", "background_model": "model-b"}, confirm=shown, row=row_a
    )
    assert shown.call_args.args[1]["args"]["后台模型"].startswith("未设置（跟随默认模型 Model A")
    old_token = shown.call_args.args[1]["confirm_token"]

    row_c = {"model_preference": {"preferred_model": "model-c"}, "other_preference": {}}
    resumed = create_autospec(
        real_hitl_confirm,
        return_value=(True, {"decisions": [{"type": "approve", "confirm_token": old_token}]}),
    )
    with patch.dict(CATALOG, {"model-c": {"display_name": "Model C", "visible": True, "provider": "p"}}):
        text, write = await _run(
            {"action": "set_account_default", "background_model": "model-b"},
            confirm=resumed,
            row=row_c,
        )
    assert "确认校验未通过" in text
    write.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra",
    [
        # An automation's turn answered through ask_user_question: the resume
        # keeps the automation's origin though the request came from the web.
        {"retried_origin": "automation"},
        {"automation_execution_id": "exec-1"},
        # Sent by a token: `la threads send` from a computer, a PAT, an OAuth client.
        {TURN_SENDER_TOKEN_KEY: "computer"},
        {TURN_SENDER_TOKEN_KEY: "pat"},
        {TURN_SENDER_TOKEN_KEY: "oauth"},
    ],
)
async def test_automation_and_token_turns_put_no_card(extra: dict[str, Any]) -> None:
    confirm = create_autospec(real_hitl_confirm, side_effect=AssertionError("no card"))
    text, write = await _run(
        {"action": "set_account_default", "model": "model-b"}, confirm=confirm, extra=extra
    )
    assert text.startswith("拒绝修改")
    write.assert_not_awaited()
    assert not is_user_started_turn(_config("user", extra=extra))


def test_the_users_own_web_turn_is_user_started() -> None:
    assert is_user_started_turn(_config("user"))
    assert is_user_started_turn(_config("user", extra={"retried_origin": "turn"}))
    assert not is_user_started_turn(_config("system"))
    assert not is_user_started_turn(
        {**_config("user"), "configurable": {"checkpoint_ns": "task:abc|x"}}
    )


@pytest.mark.asyncio
async def test_a_resumed_or_retried_token_turn_keeps_its_origin() -> None:
    run = {"metadata": {TURN_SENDER_TOKEN_KEY: "computer", "run_origin": "turn"}}
    assert await resolve_retried_turn_origin(THREAD_ID, run) == "cli"
    automation = {"metadata": {"run_origin": "automation"}}
    assert await resolve_retried_turn_origin(THREAD_ID, automation) == "automation"


@pytest.mark.asyncio
async def test_a_setting_saved_elsewhere_after_the_check_is_kept() -> None:
    """The card's token matches on resume, then another save lands before the
    write takes the lock: the write expects the values the card showed, the
    handler refuses, and the newer value stays."""
    approve = create_autospec(real_hitl_confirm, side_effect=_approve)
    changed = HTTPException(
        status_code=409,
        detail={"code": "preference_changed", "message": "changed", "keys": ["preferred_model"]},
    )
    text, write = await _run(
        {"action": "set_account_default", "model": "model-b"},
        confirm=approve,
        write_error=changed,
    )
    assert text.startswith("设置已被修改，请重新确认")
    body = write.await_args.args[0]
    assert body.expect_model_preference == {"preferred_model": "model-a"}
    assert body.expect_other_preference is None


@pytest.mark.asyncio
async def test_a_token_answer_on_a_web_turn_outranks_the_carried_user_origin() -> None:
    """A web turn's question answered by a PAT: that run carries
    ``retried_origin="turn"`` and the token; the next resume or retry reads
    ``cli``. A carried non-user origin still comes first."""
    answered_by_pat = {"metadata": {"retried_origin": "turn", TURN_SENDER_TOKEN_KEY: "pat"}}
    assert await resolve_retried_turn_origin(THREAD_ID, answered_by_pat) == "cli"
    automation_by_pat = {
        "metadata": {"retried_origin": "automation", TURN_SENDER_TOKEN_KEY: "pat"}
    }
    assert await resolve_retried_turn_origin(THREAD_ID, automation_by_pat) == "automation"
    web = {"metadata": {"retried_origin": "turn"}}
    assert await resolve_retried_turn_origin(THREAD_ID, web) == "turn"


@pytest.mark.parametrize(
    "status, continues", [("interrupted", True), ("error", True), ("cancelled", True), ("completed", False)]
)
def test_an_answer_resent_after_a_failed_resume_keeps_that_runs_origin(
    status: str, continues: bool
) -> None:
    latest = {"status": status, "metadata": {"retried_origin": "automation"}}
    prior = SimpleNamespace(latest=latest, retried=None)
    answer = SimpleNamespace(retry_of_run_id=None, hitl_response={"iid": {}})
    assert (continued_run_of(answer, prior) is latest) is continues
    message = SimpleNamespace(retry_of_run_id=None, hitl_response=None)
    assert continued_run_of(message, prior) is None
    retried = {"status": "error"}
    retry = SimpleNamespace(retry_of_run_id="run-1", hitl_response=None)
    assert continued_run_of(retry, SimpleNamespace(latest=latest, retried=retried)) is retried


@pytest.mark.asyncio
async def test_a_followed_background_card_holds_the_default_model_under_the_lock() -> None:
    """The card showed the Background model following the default model A, so
    the write expects A as well: a default saved as C before the lock is a 409."""
    approve = create_autospec(real_hitl_confirm, side_effect=_approve)
    _text, write = await _run(
        {"action": "set_account_default", "background_model": "model-b"}, confirm=approve
    )
    assert write.await_args.args[0].expect_model_preference == {
        "preferred_background_model": None,
        "background_follows": None,
        "preferred_model": "model-a",
    }


def test_a_failed_message_sent_meanwhile_does_not_lend_its_origin_to_the_answer() -> None:
    """The user's own web turn waits on a question; a PAT's plain message on
    the same thread then fails. The user's answer keeps no origin from it."""
    failed_pat_message = {"status": "error", "metadata": {TURN_SENDER_TOKEN_KEY: "pat"}}
    prior = SimpleNamespace(latest=failed_pat_message, retried=None)
    answer = SimpleNamespace(retry_of_run_id=None, hitl_response={"iid": {}})
    assert continued_run_of(answer, prior) is None
    cancelled = {"status": "cancelled", "metadata": {}}
    assert continued_run_of(answer, SimpleNamespace(latest=cancelled, retried=None)) is None


@pytest.mark.asyncio
async def test_an_auto_background_card_does_not_hold_the_default_model() -> None:
    """Background on Auto (``background_follows="deployment"``): the card shows
    「未设置」, so a change of the default model elsewhere neither moves the
    card's token nor refuses the write."""
    row = {
        "model_preference": {"preferred_model": "model-a", "background_follows": "deployment"},
        "other_preference": {},
    }
    approve = create_autospec(real_hitl_confirm, side_effect=_approve)
    _text, write = await _run(
        {"action": "set_account_default", "background_model": "model-b"}, confirm=approve, row=row
    )
    assert approve.call_args.args[1]["args"]["后台模型"].startswith("未设置（使用系统默认）")
    assert write.await_args.args[0].expect_model_preference == {
        "preferred_background_model": None,
        "background_follows": "deployment",
    }

    shown = create_autospec(real_hitl_confirm, return_value=(False, {}))
    other_default = {
        "model_preference": {"preferred_model": "model-c", "background_follows": "deployment"},
        "other_preference": {},
    }
    with patch.dict(CATALOG, {"model-c": {"display_name": "Model C", "visible": True, "provider": "p"}}):
        await _run(
            {"action": "set_account_default", "background_model": "model-b"},
            confirm=shown,
            row=other_default,
        )
    assert shown.call_args.args[1]["confirm_token"] == approve.call_args.args[1]["confirm_token"]
