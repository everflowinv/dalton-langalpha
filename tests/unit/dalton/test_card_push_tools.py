"""``dalton_card_push``: confirm card, token check, automation refusal and who sees the tool."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import pytest

from src.config import env as app_env_mod
from src.dalton.channels import outbound_gate
from src.dalton.channels.feishu import SENDER as FEISHU_SENDER
from src.dalton.services import card_push
from src.dalton.services import report_delivery as rd_svc
from src.dalton.tools import build_dalton_tools
from src.dalton.tools import card_push_tools as tool_mod
from src.server.database import user as user_db
from src.server.dependencies.principal import Principal
from src.server.handlers.checkpoint_handler import settle_resume_request
from src.server.models.chat import ChatRequest, HITLDecision, HITLResponse
from src.tools.secretary import _commands as commands_mod
from src.tools.secretary._commands import hitl_confirm as real_hitl_confirm
from src.tools.secretary._commands import puts_card
from tests.unit.dalton.test_card_push_service import (
    _BINDINGS,
    _GROUP,
    _SENDER_UID,
    _card,
    _patch_world,
)
from tests.unit.dalton.test_core_capabilities_gate import _clean_cap_env
from tests.unit.server.test_cos_confirm_authenticity import (
    INTERRUPT_ID,
    OWNER_ID,
    THREAD_ID,
    _make_raw_request,
    _set_auth_mode,
    _setup_checkpointer,
)

_ROLES = ("analyst", "chief_of_staff")
_THREAD = str(uuid4())
_CALL = "call_push_1"
_REAL_REFUSAL = outbound_gate.outbound_refusal
_REAL_LIST_DM = rd_svc.list_caller_dm_identities
_REAL_LIST_GROUPS = rd_svc.list_authorized_group_bindings
_REAL_INTERRUPT = commands_mod.interrupt


@pytest.fixture(autouse=True)
def _drop_profile_config_caches_after_test():
    yield
    from src.config.core import clear_config_cache
    from src.dalton.settings import get_dalton_config

    clear_config_cache()
    get_dalton_config.cache_clear()


def _config(**extra: Any) -> dict[str, Any]:
    return {"configurable": {"user_id": _SENDER_UID, "thread_id": _THREAD, **extra}}


def _tool() -> Any:
    (built,) = tool_mod.create_card_push_tools()
    return built


class _World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, answer: str = "approve", token: str | None = None) -> None:
        _patch_world(monkeypatch)
        monkeypatch.setattr(
            tool_mod,
            "outbound_refusal",
            create_autospec(_REAL_REFUSAL, return_value=None),
        )
        monkeypatch.setattr(
            tool_mod,
            "get_user",
            create_autospec(user_db.get_user, return_value={"name": "Sender Example"}),
        )
        self.cards_shown: list[dict[str, Any]] = []

        def _fake_hitl(action_type: str, payload: dict[str, Any]) -> tuple[bool, dict]:
            self.cards_shown.append({"type": action_type, **payload})
            decision: dict[str, Any] = {"type": answer}
            if answer == "approve":
                decision["confirm_token"] = token or payload["confirm_token"]
            return answer == "approve", {"decisions": [decision]}

        monkeypatch.setattr(tool_mod, "hitl_confirm", create_autospec(real_hitl_confirm, side_effect=_fake_hitl))
        self.save = create_autospec(
            card_push.save_card_push,
            return_value={"ok": True, "created": True, "status": "pending", "delivery_confirmed": False},
        )
        self.dispatch = create_autospec(
            card_push.dispatch_card_push,
            return_value={
                "ok": True,
                "status": "sent",
                "delivery_confirmed": True,
                "payload": {"cards": []},
                "results": [{"target": _GROUP, "status": "sent"}],
            },
        )
        monkeypatch.setattr(tool_mod, "save_card_push", self.save)
        monkeypatch.setattr(tool_mod, "dispatch_card_push", self.dispatch)


async def _push(**kwargs: Any) -> dict[str, Any]:
    args: dict[str, Any] = {"action": "push", "targets": [_GROUP], "cards": [_card()]}
    args.update(kwargs)
    config = args.pop("config", _config())
    raw = await _tool().coroutine(**args, config=config, tool_call_id=_CALL)
    return json.loads(raw)


# --- ① targets, confirm, cancel ------------------------------------------------


@pytest.mark.asyncio
async def test_targets_lists_own_dm_and_open_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    _World(monkeypatch)
    monkeypatch.setattr(
        rd_svc,
        "list_caller_dm_identities",
        create_autospec(
            _REAL_LIST_DM,
            return_value=[{"platform": "feishu", "target": "feishu:user:ou_example_self"}],
        ),
    )
    other_group = "feishu:chat:oc_example_other_group"
    monkeypatch.setattr(
        rd_svc,
        "list_authorized_group_bindings",
        create_autospec(
            _REAL_LIST_GROUPS,
            return_value=[
                *_BINDINGS,
                {**_BINDINGS[0], "target": other_group, "chat_name": "Other Group"},
            ],
        ),
    )
    statuses = create_autospec(
        FEISHU_SENDER.group_membership_statuses,
        return_value={_GROUP: (True, "member", None), other_group: (False, "not_group_member", "no")},
    )
    monkeypatch.setattr(FEISHU_SENDER, "group_membership_statuses", statuses)
    raw = await _tool().coroutine(action="targets", config=_config(), tool_call_id=_CALL)
    assert {t.canonical for t in statuses.call_args.args[1]} == {_GROUP, other_group}
    assert json.loads(raw)["targets"] == [
        {"target": "feishu:user:ou_example_self", "label": "本人私信", "kind": "dm"},
        {"target": _GROUP, "label": "Push Group", "kind": "group"},
    ]


@pytest.mark.asyncio
async def test_cancel_saves_and_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch, answer="reject")
    result = await _push()
    assert result["code"] == "cancelled"
    world.save.assert_not_called()
    world.dispatch.assert_not_called()
    (shown,) = world.cards_shown
    assert shown["type"] == "dalton_card_push"
    assert shown["args"]["发送方"] == "Sender Example"
    assert shown["args"]["卡片张数"] == 1
    assert shown["args"]["目标"] == ["Push Group（群，feishu:chat:oc_example_push_group）"]
    assert shown["args"]["卡片 1 预览"] == "Push / hello"


@pytest.mark.asyncio
async def test_confirm_saves_then_sends_and_returns_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch)
    result = await _push()
    assert result["delivery_confirmed"] is True
    assert "payload" not in result
    pid = card_push.card_push_id(thread_id=_THREAD, tool_call_id=_CALL)
    assert world.save.call_args.kwargs["push_id"] == pid
    assert world.save.call_args.kwargs["targets"] == [_GROUP]
    world.dispatch.assert_called_once_with(pid)


@pytest.mark.asyncio
async def test_unknown_delivery_says_how_to_send_again(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch)
    world.dispatch.return_value = {"ok": True, "status": "unknown", "delivery_confirmed": False}
    result = await _push()
    assert result["status"] == "unknown"
    assert "push_id" in result["hint"]


@pytest.mark.asyncio
async def test_resend_needs_a_push_of_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch)
    pid = str(uuid4())
    loader = create_autospec(card_push.load_card_push_rows, return_value=[{"user_id": "someone-else"}])
    monkeypatch.setattr(tool_mod, "load_card_push_rows", loader)
    assert (await _push(push_id=pid))["code"] == "push_not_found"
    loader.return_value = [{"user_id": _SENDER_UID}]
    await _push(push_id=pid)
    assert world.save.call_args.kwargs["push_id"] == pid


@pytest.mark.asyncio
async def test_preview_keeps_eight_lines_and_300_chars(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch, answer="reject")
    await _push(cards=[_card("\n".join(f"line {i}" for i in range(20)))])
    assert world.cards_shown[0]["args"]["卡片 1 预览"].count(" / ") == tool_mod.PREVIEW_MAX_LINES - 1
    world.cards_shown.clear()
    await _push(cards=[_card("x" * 1000)])
    assert len(world.cards_shown[0]["args"]["卡片 1 预览"]) <= tool_mod.PREVIEW_MAX_CHARS + 3


@pytest.mark.asyncio
async def test_checks_run_before_the_card(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch)
    monkeypatch.setattr(
        tool_mod,
        "outbound_refusal",
        create_autospec(_REAL_REFUSAL, return_value=("colleague_outbound_blocked", "blocked")),
    )
    assert (await _push())["code"] == "colleague_outbound_blocked"
    assert world.cards_shown == []


# --- ② token mismatch -------------------------------------------------------------


@pytest.mark.asyncio
async def test_token_mismatch_is_scope_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch, token="0" * 64)
    result = await _push()
    assert result["code"] == "scope_changed"
    world.save.assert_not_called()
    world.dispatch.assert_not_called()


@pytest.mark.asyncio
async def test_web_approval_passes_the_resume_check_and_sends(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real resume check leaves the initiator's web approval as it is, so the push goes out."""
    world = _World(monkeypatch)
    monkeypatch.setattr(tool_mod, "hitl_confirm", real_hitl_confirm)
    asked: list[dict[str, Any]] = []
    answer: dict[str, Any] = {"decisions": [{"type": "reject"}]}

    def _interrupt(value: dict[str, Any]) -> dict[str, Any]:
        asked.append(value["action_requests"][0])
        return answer

    monkeypatch.setattr(commands_mod, "interrupt", create_autospec(_REAL_INTERRUPT, side_effect=_interrupt))
    assert (await _push())["code"] == "cancelled"
    request = asked[0]

    _set_auth_mode(monkeypatch, "supabase")
    intr = SimpleNamespace(id=INTERRUPT_ID, value={"action_requests": [request]})
    _setup_checkpointer(
        monkeypatch,
        SimpleNamespace(
            config={"configurable": {"checkpoint_id": "cp-newest"}},
            checkpoint={"channel_values": {}},
            pending_writes=[("task-1", "__interrupt__", [intr])],
        ),
    )
    body = ChatRequest(
        messages=[],
        hitl_response={
            INTERRUPT_ID: HITLResponse(
                decisions=[HITLDecision(type="approve", confirm_token=request["confirm_token"])]
            )
        },
    )
    settled = await settle_resume_request(
        THREAD_ID,
        body,
        principal=Principal(user_id=OWNER_ID, auth="session"),  # type: ignore[arg-type]
        raw_request=_make_raw_request(),
        thread_meta={"user_id": OWNER_ID, "workspace_owner_id": OWNER_ID},
    )
    answer = settled.hitl_response[INTERRUPT_ID].model_dump()
    assert not answer.get("scope_changed")

    result = await _push()
    assert result["delivery_confirmed"] is True
    world.save.assert_called_once()


@pytest.mark.asyncio
async def test_resume_marked_scope_changed_is_reported_as_such(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch)
    monkeypatch.setattr(tool_mod, "hitl_confirm", real_hitl_confirm)
    rewritten = HITLResponse(decisions=[HITLDecision(type="approve")], scope_changed=True).model_dump()
    monkeypatch.setattr(commands_mod, "interrupt", create_autospec(_REAL_INTERRUPT, return_value=rewritten))
    assert (await _push())["code"] == "scope_changed"
    world.save.assert_not_called()


# --- ③ automation runs ------------------------------------------------------------


@pytest.mark.asyncio
async def test_automation_turn_is_sent_to_automation_report(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch)
    result = await _push(config=_config(automation_execution_id="exec-1"))
    assert result["code"] == "use_automation_report"
    assert world.cards_shown == []


def test_push_puts_a_card_and_targets_does_not() -> None:
    assert puts_card("dalton_card_push", {"action": "push"}) is True
    assert puts_card("dalton_card_push", {"action": "targets"}) is False


# --- ④ who sees the tool ---------------------------------------------------------


@pytest.mark.parametrize("role", _ROLES)
@pytest.mark.parametrize("tier", ["internal", "admin"])
def test_internal_members_see_the_tool(role: str, tier: str) -> None:
    assert "dalton_card_push" in {t.name for t in build_dalton_tools(role, None, user_tier=tier)}


@pytest.mark.parametrize("role", _ROLES)
def test_external_members_do_not_see_the_tool(role: str) -> None:
    assert "dalton_card_push" not in {t.name for t in build_dalton_tools(role, None, user_tier="external")}


@pytest.mark.parametrize("role", _ROLES)
def test_no_card_sender_means_no_tool(role: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "false")
    assert tool_mod.create_card_push_tools() == []
    assert "dalton_card_push" not in {t.name for t in build_dalton_tools(role, None, user_tier="admin")}


@pytest.mark.parametrize("role", _ROLES)
def test_core_profile_has_no_tool(role: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_cap_env(monkeypatch, dalton_profile="core")
    monkeypatch.setattr(app_env_mod, "CHANNEL_GATEWAY_URL", "http://127.0.0.1:8962")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "tok-test")
    assert "dalton_card_push" not in {t.name for t in build_dalton_tools(role, None, user_tier="admin")}


def test_feishu_preview_reads_title_and_text() -> None:
    card = {
        "schema": "2.0",
        "header": {"title": {"tag": "plain_text", "content": "Daily"}},
        "body": {
            "elements": [
                {"tag": "markdown", "content": "**a**\n\nb"},
                {"tag": "column_set", "columns": [{"elements": [{"tag": "div", "text": {"content": "c"}}]}]},
            ]
        },
    }
    assert FEISHU_SENDER.preview_lines(card) == ["Daily", "**a**", "b", "c"]
