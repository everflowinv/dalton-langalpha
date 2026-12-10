"""Card push service: push ids, save-time checks, and the gateway-time re-check.

Saving and sending against a real database are in
``tests/integration/dalton/test_card_push_db.py``.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import create_autospec
from uuid import UUID, uuid4

import pytest

from src.dalton.channels import outbound_gate
from src.dalton.channels.card_sender import (
    GroupSenderDenial,
    PreparedCards,
    card_sender_for,
)
from src.dalton.channels.feishu import SENDER as FEISHU_SENDER
from src.dalton.database import automation_reports as reports
from src.dalton.database import data_task_notifications as dtn
from src.dalton.notify import dispatch as notify_dispatch
from src.dalton.services import card_push
from src.dalton.services import report_delivery as rd_svc

_SENDER_UID = "user-internal-1"
_GROUP = "feishu:chat:oc_example_push_group"
_BINDINGS = [
    {
        "platform": "feishu",
        "chat_address": "feishu:oc_example_push_group",
        "target": _GROUP,
        "chat_name": "Push Group",
        "workspace_id": None,
    }
]


def _card(text: str = "hello") -> dict[str, Any]:
    return {
        "schema": "2.0",
        "header": {"title": {"tag": "plain_text", "content": "Push"}},
        "body": {"elements": [{"tag": "markdown", "content": text}]},
    }


def _patch_world(
    monkeypatch: pytest.MonkeyPatch,
    *,
    tier: str = "admin",
    bindings: list[dict[str, Any]] | None = None,
    sender: Any = FEISHU_SENDER,
    refusal: tuple[str, str] | None = None,
    member: bool = True,
) -> Any:
    monkeypatch.setattr(
        rd_svc,
        "get_user_tier",
        create_autospec(rd_svc.get_user_tier, return_value=tier),
    )
    monkeypatch.setattr(
        rd_svc,
        "list_caller_dm_identities",
        create_autospec(rd_svc.list_caller_dm_identities, return_value=[]),
    )
    monkeypatch.setattr(
        rd_svc,
        "list_authorized_group_bindings",
        create_autospec(
            rd_svc.list_authorized_group_bindings,
            return_value=_BINDINGS if bindings is None else bindings,
        ),
    )
    monkeypatch.setattr(
        card_push,
        "card_sender_for",
        create_autospec(card_sender_for, return_value=sender),
    )
    monkeypatch.setattr(
        outbound_gate,
        "outbound_refusal",
        create_autospec(outbound_gate.outbound_refusal, return_value=refusal),
    )
    monkeypatch.setattr(
        FEISHU_SENDER,
        "member_identity",
        create_autospec(FEISHU_SENDER.member_identity, return_value="ou_example_sender"),
    )
    group_check = create_autospec(
        FEISHU_SENDER.check_group_sender,
        return_value=None
        if member
        else GroupSenderDenial(code="not_group_member", message="not in the group"),
    )
    monkeypatch.setattr(FEISHU_SENDER, "check_group_sender", group_check)
    return group_check


class _Cursor:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.statements: list[str] = []

    async def execute(self, sql: str, params: Any = None) -> None:
        self.statements.append(sql)

    async def fetchall(self) -> list[dict[str, Any]]:
        return list(self.rows)


def _push_row(push_id: str, target: str = _GROUP, cards: int = 2) -> dict[str, Any]:
    return {
        "delivery_id": str(uuid4()),
        "execution_id": push_id,
        "automation_id": None,
        "user_id": _SENDER_UID,
        "channel": "feishu",
        "target": target,
        "status": "pending",
        "error_code": None,
        "attempt_count": 0,
        "payload_json": {
            "source": "card_push",
            "content_kind": "cards",
            "content_sha256": "x" * 64,
            "cards": [_card(str(i)) for i in range(cards)],
            "expected_item_count": cards,
            "target_snapshot": [target],
            "thread_id": str(uuid4()),
            "sender_user_id": _SENDER_UID,
        },
    }


# --- push id ---------------------------------------------------------------


def test_push_id_is_stable_per_tool_call_and_per_report_run() -> None:
    thread = str(uuid4())
    first = card_push.card_push_id(thread_id=thread, tool_call_id="call_1")
    assert UUID(first)
    assert first == card_push.card_push_id(thread_id=thread, tool_call_id="call_1")
    assert first != card_push.card_push_id(thread_id=thread, tool_call_id="call_2")

    aid = str(uuid4())
    resumed = card_push.card_push_id(automation_id=aid, report_run_id="digest-1")
    assert resumed == card_push.card_push_id(automation_id=aid, report_run_id="digest-1")
    assert resumed != card_push.card_push_id(automation_id=aid, report_run_id="digest-2")
    assert resumed != first
    with pytest.raises(ValueError):
        card_push.card_push_id(automation_id=aid)


# --- save-time checks (no database reached) ----------------------------------


@pytest.mark.asyncio
async def test_save_refuses_external_sender(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_world(monkeypatch, tier="external")
    result = await card_push.save_card_push(
        push_id=str(uuid4()),
        sender_user_id=_SENDER_UID,
        thread_id=str(uuid4()),
        targets=[_GROUP],
        cards=[_card()],
    )
    assert result["ok"] is False
    assert result["code"] == "forbidden"


@pytest.mark.asyncio
async def test_save_refuses_target_without_card_sender(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_world(monkeypatch, sender=None)
    result = await card_push.save_card_push(
        push_id=str(uuid4()),
        sender_user_id=_SENDER_UID,
        thread_id=str(uuid4()),
        targets=[_GROUP],
        cards=[_card()],
    )
    assert result["code"] == "invalid_target"


@pytest.mark.asyncio
async def test_save_returns_card_invalid_from_the_sender(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_world(monkeypatch)

    class _Err:
        message = "bad element"

        def to_dict(self) -> dict[str, Any]:
            return {"message": self.message, "path": "body.elements[0]"}

    monkeypatch.setattr(
        FEISHU_SENDER,
        "prepare_cards",
        create_autospec(
            FEISHU_SENDER.prepare_cards,
            return_value=PreparedCards(cards=[_card()], errors=[_Err()]),
        ),
    )
    result = await card_push.save_card_push(
        push_id=str(uuid4()),
        sender_user_id=_SENDER_UID,
        thread_id=str(uuid4()),
        targets=[_GROUP],
        cards=[_card()],
    )
    assert result["code"] == "card_invalid"
    assert result["errors"] == [{"message": "bad element", "path": "body.elements[0]"}]


@pytest.mark.asyncio
async def test_save_refuses_unbound_group(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_world(monkeypatch, bindings=[])
    result = await card_push.save_card_push(
        push_id=str(uuid4()),
        sender_user_id=_SENDER_UID,
        thread_id=str(uuid4()),
        targets=[_GROUP],
        cards=[_card()],
    )
    assert result["code"] == "unauthorized_group"


@pytest.mark.asyncio
async def test_admin_cannot_push_to_someone_elses_dm(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_world(monkeypatch, tier="admin")
    result = await card_push.save_card_push(
        push_id=str(uuid4()),
        sender_user_id=_SENDER_UID,
        thread_id=str(uuid4()),
        targets=["feishu:user:ou_example_other_user"],
        cards=[_card()],
    )
    assert result["code"] == "dm_not_bound"


@pytest.mark.parametrize("tier", ["admin", "internal"])
@pytest.mark.asyncio
async def test_save_requires_group_membership_for_every_sender(
    monkeypatch: pytest.MonkeyPatch, tier: str
) -> None:
    group_check = _patch_world(monkeypatch, tier=tier, member=False)
    result = await card_push.save_card_push(
        push_id=str(uuid4()),
        sender_user_id=_SENDER_UID,
        thread_id=str(uuid4()),
        targets=[_GROUP],
        cards=[_card()],
    )
    assert result["code"] == "not_group_member"
    group_check.assert_called_once()


@pytest.mark.asyncio
async def test_report_target_check_keeps_the_admin_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    group_check = _patch_world(monkeypatch, tier="admin", member=False)
    checked = await rd_svc.check_target_for_sender(_SENDER_UID, _GROUP)
    assert checked.kind == "group"
    group_check.assert_not_called()


# --- gateway-time re-check -------------------------------------------------


@pytest.mark.asyncio
async def test_authorize_returns_none_without_push_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_world(monkeypatch)
    cur = _Cursor([])
    assert await card_push.authorize_card_push_target(
        cur, object(), run_id=str(uuid4()), target=_GROUP
    ) is None


@pytest.mark.asyncio
async def test_authorize_builds_a_report_shaped_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_world(monkeypatch)
    push_id = str(uuid4())
    cur = _Cursor([_push_row(push_id)])
    decision = await card_push.authorize_card_push_target(
        cur, object(), run_id=push_id, target=_GROUP
    )
    assert decision is not None and decision["allowed"] is True
    assert decision["owner_user_id"] == _SENDER_UID
    assert [item["kind"] for item in decision["items"]] == [FEISHU_SENDER.card_item_kind] * 2
    auth = dtn._authorized_target_from_report(decision)
    assert auth.allowed is True
    assert auth.run_id == push_id
    assert auth.canonical_target_address == "feishu:oc_example_push_group"
    assert len(auth.plan.items) == 2
    assert auth.create_outer_row is False


@pytest.mark.parametrize(
    ("world", "code"),
    [
        ({"tier": "external"}, "forbidden"),
        ({"bindings": []}, "unauthorized_group"),
        ({"member": False}, "not_group_member"),
        ({"sender": None}, "capability_disabled"),
        (
            {"refusal": ("personal_integration_private_only", "private")},
            "personal_integration_private_only",
        ),
    ],
)
@pytest.mark.asyncio
async def test_authorize_denies_when_sender_target_or_channel_changed(
    monkeypatch: pytest.MonkeyPatch,
    world: dict[str, Any],
    code: str,
) -> None:
    _patch_world(monkeypatch, **world)
    push_id = str(uuid4())
    decision = await card_push.authorize_card_push_target(
        _Cursor([_push_row(push_id)]), object(), run_id=push_id, target=_GROUP
    )
    assert decision is not None
    assert decision["allowed"] is False
    assert decision["deny_code"] == code
    auth = dtn._authorized_target_from_report(decision)
    assert auth.allowed is False and auth.deny_code == code


@pytest.mark.asyncio
async def test_authorize_skips_a_target_not_in_the_push(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_world(monkeypatch)
    push_id = str(uuid4())
    decision = await card_push.authorize_card_push_target(
        _Cursor([_push_row(push_id)]),
        object(),
        run_id=push_id,
        target="feishu:chat:oc_example_other_group",
    )
    assert decision is not None
    assert decision["deny_code"] == "target_not_routed"


@pytest.mark.asyncio
async def test_saved_report_branch_runs_only_without_push_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _report(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"scope": "none"}

    report_auth = create_autospec(reports.authorize_saved_report_target, side_effect=_report)
    monkeypatch.setattr(reports, "authorize_saved_report_target", report_auth)
    _patch_world(monkeypatch)
    push_id = str(uuid4())
    auth = await dtn._authorize_saved_report_in_tx(
        _Cursor([_push_row(push_id)]), object(), execution_id=push_id, target=_GROUP
    )
    assert auth is not None and auth.allowed is True
    report_auth.assert_not_called()

    none = await dtn._authorize_saved_report_in_tx(
        _Cursor([]), object(), execution_id=push_id, target=_GROUP
    )
    assert none is None
    report_auth.assert_called_once()


# --- shared dispatch and retry ---------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_card_push_uses_the_shared_batch_sender(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _batch(execution_id: str, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "status": "sent", "delivery_confirmed": True}

    shared = create_autospec(notify_dispatch.dispatch_saved_card_batch, side_effect=_batch)
    monkeypatch.setattr(notify_dispatch, "dispatch_saved_card_batch", shared)
    push_id = str(uuid4())
    view = await card_push.dispatch_card_push(push_id.upper())
    assert view["push_id"] == push_id
    _, kwargs = shared.call_args
    assert shared.call_args.args[0] == push_id
    assert kwargs["load_rows_fn"] is card_push.load_card_push_rows
    assert kwargs["claim_fn"] is notify_dispatch.claim_saved_card_push


@pytest.mark.asyncio
async def test_automation_report_dispatch_goes_through_the_shared_batch_sender(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _batch(execution_id: str, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True}

    shared = create_autospec(notify_dispatch.dispatch_saved_card_batch, side_effect=_batch)
    monkeypatch.setattr(notify_dispatch, "dispatch_saved_card_batch", shared)
    await notify_dispatch.dispatch_automation_report("exec-1")
    kwargs = shared.call_args.kwargs
    assert kwargs["load_rows_fn"] is reports.load_execution_report_rows
    assert kwargs["claim_fn"] is notify_dispatch.claim_saved_report_delivery


def test_card_push_rows_are_claimable_but_never_auto_retried() -> None:
    assert notify_dispatch._CLAIMABLE_DELIVERY_SOURCES["card_push"] == "card_push"
    import inspect

    source = inspect.getsource(notify_dispatch.retry_failed_notify_deliveries)
    exclusion = source.split("'watchlist_owner_rebind_notice'", 1)[1].split(")", 1)[0]
    assert "'card_push'" in exclusion


def test_push_payload_is_not_a_report_payload() -> None:
    payload = _push_row(str(uuid4()))["payload_json"]
    assert card_push.is_card_push_payload(payload)
    assert not reports.is_automation_report_payload(payload)
    json.dumps(payload)


# --- same push id, another sender or other targets ---------------------------


class _Conn:
    def __init__(self, cur: Any) -> None:
        self.cur = cur

    def transaction(self) -> Any:
        return _Ctx(None)

    def cursor(self, row_factory: Any = None) -> Any:
        return _Ctx(self.cur)


class _Ctx:
    def __init__(self, value: Any) -> None:
        self.value = value

    async def __aenter__(self) -> Any:
        return self.value

    async def __aexit__(self, *exc: Any) -> None:
        return None


@pytest.mark.parametrize(
    ("row_user", "row_target"),
    [("someone-else", _GROUP), (_SENDER_UID, "feishu:chat:oc_example_other_group")],
)
@pytest.mark.asyncio
async def test_same_push_id_for_another_sender_or_targets_is_refused(
    monkeypatch: pytest.MonkeyPatch, row_user: str, row_target: str
) -> None:
    _patch_world(monkeypatch)
    thread = str(uuid4())
    checked = await card_push.check_card_push(
        sender_user_id=_SENDER_UID, thread_id=thread, targets=[_GROUP], cards=[_card()]
    )
    assert isinstance(checked, card_push.CheckedCardPush)
    cur = _Cursor(
        [
            {
                "delivery_id": str(uuid4()),
                "user_id": row_user,
                "target": row_target,
                "payload_json": {"source": "card_push", "content_sha256": checked.content_sha256},
            }
        ]
    )
    monkeypatch.setattr(
        card_push,
        "get_db_connection",
        create_autospec(card_push.get_db_connection, side_effect=lambda *a, **k: _Ctx(_Conn(cur))),
    )
    result = await card_push.save_card_push(
        push_id=str(uuid4()),
        sender_user_id=_SENDER_UID,
        thread_id=thread,
        targets=[_GROUP],
        cards=[_card()],
    )
    assert result["ok"] is False
    assert result["code"] == "scope_changed"
    assert not any("INSERT" in sql for sql in cur.statements)
