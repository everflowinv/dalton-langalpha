"""Step 5: report delivery asks the channel plugin, not Feishu by name."""

from __future__ import annotations

from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton.channel_targets import (
    TARGET_FORMATS,
    ChannelTarget,
    is_group_target,
    is_unprompted_dm,
    target_format_error,
)
from src.dalton.channels.card_sender import PreparedCards, card_item_kinds
from src.dalton.channels.feishu import SENDER as FEISHU_SENDER
from src.dalton.channels.feishu import membership as feishu_membership
from src.dalton.data_jobs import notification_payloads as payloads
from src.dalton.database import automation_reports as reports
from src.dalton.database import data_task_notifications as dtn
from src.dalton.services import report_delivery as rd_svc

_LONG_CARD: dict[str, Any] = {
    "schema": "2.0",
    "header": {"title": {"tag": "plain_text", "content": "长卡片"}},
    "body": {
        "elements": [
            {"tag": "markdown", "content": f"第 {i} 段 " + "内容" * 400} for i in range(40)
        ]
    },
}
_SHORT_CARD: dict[str, Any] = {
    "schema": "2.0",
    "header": {"title": {"tag": "plain_text", "content": "短卡片"}},
    "body": {"elements": [{"tag": "markdown", "content": "正文"}]},
}


def test_target_format_errors_name_the_kind_or_list_the_forms() -> None:
    assert target_format_error("feishu:chat:not_oc") == "非法的飞书群目标格式: 'feishu:chat:not_oc'"
    assert target_format_error("weixin:user:a b") == "非法的微信私信目标格式: 'weixin:user:a b'"
    forms = " / ".join(TARGET_FORMATS)
    assert target_format_error("feishu:@me") == f"暂不支持该目标格式 'feishu:@me'；仅支持 {forms}"
    assert target_format_error("slack:x") == f"非法的发送目标格式 'slack:x'；应使用 {forms}"
    with pytest.raises(rd_svc.ReportDeliveryError, match="非法的 ?Discord 频道目标格式"):
        rd_svc.parse_delivery_target("discord:channel:abc")


def test_unprompted_dm_and_group_prefixes() -> None:
    assert is_unprompted_dm("feishu:user:ou_abc")
    assert is_unprompted_dm("discord:user:123456")
    assert not is_unprompted_dm("weixin:user:wx_1")
    assert not is_unprompted_dm("feishu:chat:oc_abc")
    assert is_group_target("feishu:chat:oc_abc")
    assert is_group_target("discord:channel:123456")
    assert not is_group_target("feishu:user:ou_abc")
    assert not is_group_target("weixin:user:wx_1")


def test_feishu_sender_size_limits_split_and_fingerprint_wrap_the_card_modules() -> None:
    assert FEISHU_SENDER.fits_one_message(_SHORT_CARD) is True
    assert FEISHU_SENDER.fits_one_message(_LONG_CARD) is False
    chunks, err = FEISHU_SENDER.split_card(_LONG_CARD)
    assert err is None
    assert chunks == payloads.split_feishu_card_to_chunks(_LONG_CARD)
    assert len(chunks) > 1 and all(FEISHU_SENDER.fits_one_message(c) for c in chunks)
    assert FEISHU_SENDER.body_fingerprint(chunks) == FEISHU_SENDER.body_fingerprint([_LONG_CARD])
    assert FEISHU_SENDER.card_target_formats == ("feishu:chat:oc_*", "feishu:user:ou_*")


class _RecordingSender:
    """Accepts any card; ``max_elements`` decides what fits and how a card is split."""

    platform = "discord"
    card_item_kind = "recording_card"

    def __init__(self, max_elements: int) -> None:
        self.max_elements = max_elements
        self.split_calls = 0

    def is_card(self, card: Any) -> bool:
        return True

    def prepare_cards(self, cards: Any) -> PreparedCards:
        return PreparedCards(cards=list(cards))

    def fits_one_message(self, card: Any) -> bool:
        return len(card["body"]["elements"]) <= self.max_elements

    def split_card(self, card: Any) -> tuple[list[dict[str, Any]], str | None]:
        self.split_calls += 1
        elements = card["body"]["elements"]
        step = self.max_elements
        return [
            {**card, "body": {"elements": elements[i : i + step]}}
            for i in range(0, len(elements), step)
        ], None


def test_card_batch_limits_and_splitting_come_from_the_sender() -> None:
    sender = _RecordingSender(max_elements=2)
    stored, err = reports.prepare_card_batch([_LONG_CARD], sender)
    assert err is None and len(stored) == 20 and sender.split_calls == 1

    roomy = _RecordingSender(max_elements=100)
    stored, err = reports.prepare_card_batch([_LONG_CARD], roomy)
    assert err is None and stored == [_LONG_CARD] and roomy.split_calls == 0


@pytest.mark.parametrize("profile", ["everflow", "core"])
def test_report_plan_reads_the_senders_gateway_card_type(
    monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    """Saved batches are read whatever the switch; sending is gated elsewhere."""
    monkeypatch.setenv("DALTON_PROFILE", profile)
    assert card_item_kinds() == frozenset({"feishu_card"})
    item = {"kind": "feishu_card", "item_index": 0, "card": _SHORT_CARD}
    plan = dtn._resolved_plan_from_report_items(run_id="r1", job_key="j1", items=[item])
    assert plan is not None and plan.items[0].kind == "feishu_card"
    assert plan.items[0].card == _SHORT_CARD
    other = dict(item, kind="other_card")
    assert dtn._resolved_plan_from_report_items(run_id="r1", job_key="j1", items=[other]) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["everflow", "core"])
async def test_group_target_membership_goes_through_the_gateway_only_when_the_channel_is_on(
    monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    monkeypatch.setenv("DALTON_PROFILE", profile)
    target = "feishu:chat:oc_group_plugin_1"
    context = rd_svc.TargetCheckContext(
        caller_tier="internal",
        caller_dm_set=set(),
        owner_dm_set=set(),
        bindings_by_target={
            target: {"chat_name": "Plugin Group", "workspace_id": None, "target": target}
        },
    )
    get_open_id = create_autospec(
        feishu_membership.get_feishu_open_id_for_user, return_value="ou_member_plugin"
    )
    monkeypatch.setattr(feishu_membership, "get_feishu_open_id_for_user", get_open_id)
    bridge = create_autospec(
        feishu_membership.post_bridge_feishu, return_value={"ok": True, "is_member": True}
    )
    monkeypatch.setattr(feishu_membership, "post_bridge_feishu", bridge)

    if profile == "core":
        with pytest.raises(rd_svc.ReportDeliveryError) as exc_info:
            await rd_svc.check_target_for_sender("user-plugin", target, context=context)
        assert exc_info.value.code == "admin_only_channel"
        get_open_id.assert_not_awaited()
        bridge.assert_not_awaited()
        return

    checked = await rd_svc.check_target_for_sender("user-plugin", target, context=context)
    assert checked.kind == "group"
    assert checked.label == f"Plugin Group（群，{target}）"
    bridge.assert_awaited_once_with(
        "chat-member", {"chat_id": "oc_group_plugin_1", "open_id": "ou_member_plugin"}
    )

    bridge.return_value = {"ok": True, "is_member": False}
    context.sender_identities.clear()
    with pytest.raises(rd_svc.ReportDeliveryError) as exc_info:
        await rd_svc.check_target_for_sender("user-plugin", target, context=context)
    assert exc_info.value.code == "not_group_member"


@pytest.mark.asyncio
async def test_group_membership_statuses_key_by_canonical_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The listing backfills by canonical target, which the sender returns as keys."""
    calls: list[tuple[str, str]] = []

    async def _verify(chat_id: str, open_id: str) -> tuple[bool, str | None]:
        calls.append((chat_id, open_id))
        return True, None

    monkeypatch.setattr(feishu_membership, "verify_feishu_chat_member", _verify)
    statuses = await FEISHU_SENDER.group_membership_statuses(
        "ou_member_plugin",
        [ChannelTarget("feishu", "group", "oc_group_plugin_1")],
        concurrency=2,
        total_timeout_s=5,
    )
    assert statuses == {"feishu:chat:oc_group_plugin_1": (True, "member", None)}
    assert calls == [("oc_group_plugin_1", "ou_member_plugin")]

