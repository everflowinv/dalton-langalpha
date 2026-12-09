"""Channel card senders: report card bytes unchanged, capability-gated loading."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from src.dalton.capabilities import CAPABILITY_SPECS, CapabilityId
from src.dalton.channel_targets import ChannelTarget
from src.dalton.channels import card_sender as card_sender_mod
from src.dalton.channels.card_sender import PreparedCards, card_sender_for, card_senders
from src.dalton.channels.feishu import SENDER as FEISHU_SENDER
from src.dalton.database import automation_reports as reports

_REPO = Path(__file__).resolve().parents[3]

_MD_CARD: dict[str, Any] = {
    "schema": "2.0",
    "header": {"title": {"tag": "plain_text", "content": "早报 AAPL"}, "template": "blue"},
    "body": {
        "elements": [
            {"tag": "markdown", "content": "**要点**\n- 营收 +5%\n- [来源](https://example.com/a)"},
            {"tag": "hr"},
            {"tag": "markdown", "content": "风险：汇率"},
        ]
    },
}
_SECOND_CARD: dict[str, Any] = {
    "schema": "2.0",
    "header": {"title": {"tag": "plain_text", "content": "第二张"}},
    "body": {"elements": [{"tag": "markdown", "content": "补充 | 表格\n--- | ---\n1 | 2"}]},
}
_LEGACY_CARD: dict[str, Any] = {
    "schema": "2.0",
    "header": {"title": "旧标题", "subtitle": "副标题", "text_tag_list": ["标签"]},
    "body": {
        "elements": [
            {"tag": "lark_md", "content": "旧 lark_md 文本"},
            {"tag": "plain_text", "text": {"content": "旧纯文本"}},
            {
                "tag": "column_set",
                "columns": [{"tag": "column", "elements": [{"tag": "text", "content": "列内文本"}]}],
            },
            {"tag": "hr"},
        ]
    },
}
_LONG_CARD: dict[str, Any] = {
    "schema": "2.0",
    "header": {"title": {"tag": "plain_text", "content": "长卡片"}},
    "body": {
        "elements": [
            {"tag": "markdown", "content": f"第 {i} 段 " + "内容" * 400} for i in range(40)
        ]
    },
}

# (cards, stored card count, sha256 of stored card bytes, content_sha256),
# computed on the code before the sender existed (normalize_feishu_cards, then
# prepare_automation_report_content).
_PARITY_CASES = {
    "markdown_hr": (
        [_MD_CARD],
        1,
        "509ea79fa459780c313d8eaddbaf942229503eb0051a68728ab3554426bd1112",
        "76a0120550039c3ef3cc352653510945b3054220eabb64392353f11bc69f72bd",
    ),
    "multi": (
        [_MD_CARD, _SECOND_CARD],
        2,
        "7b7b63391ba2e44615f878909cdba9bc6162b268cb8ccc69c2fe65571c452693",
        "dbce6a70b891232493809746fd1c4ed89ffebbc36725a68eb62671ef58dd2133",
    ),
    "legacy_fields": (
        [_LEGACY_CARD],
        1,
        "f3681a978026c4eae2d5b71df1a8caf08e9e9964497ebbcf9e57df78f2963179",
        "43b6299838647a80503cce8ed3cfc9d043ad1212b9949a13e530b84fb94542ec",
    ),
    "nested_list": (
        [[_MD_CARD]],
        1,
        "509ea79fa459780c313d8eaddbaf942229503eb0051a68728ab3554426bd1112",
        "76a0120550039c3ef3cc352653510945b3054220eabb64392353f11bc69f72bd",
    ),
    "split_oversized": (
        [_LONG_CARD],
        4,
        "3a05b86768a8c6f6b6f3338b38832a84adb55e031d9490c675612c3a5bb6b3ff",
        "94a1e912cc77aaa048c1890b26ca7c0ba495b17c2609c2b6f6d4fa8bf4745a52",
    ),
}


@pytest.mark.parametrize("case", sorted(_PARITY_CASES))
def test_report_card_bytes_and_digest_match_pre_sender_values(case: str) -> None:
    cards, count, bytes_sha, content_sha = _PARITY_CASES[case]
    (sender,) = card_senders()
    prepared_cards = sender.prepare_cards(cards)
    # The oversized card is refused by the tool (card_too_large) but still split
    # when it reaches storage another way, so only its stored bytes are pinned.
    assert (prepared_cards.errors == []) is (case != "split_oversized")
    prepared, err = reports.prepare_automation_report_content(
        profile="general-card-report",
        cards=prepared_cards.cards,
        failure_text=None,
    )
    assert err is None and prepared is not None
    stored = json.dumps(prepared["cards"], ensure_ascii=False, separators=(",", ":")).encode()
    assert len(prepared["cards"]) == count
    assert hashlib.sha256(stored).hexdigest() == bytes_sha
    assert prepared["content_sha256"] == content_sha


def test_legacy_fields_are_normalized_with_warnings() -> None:
    result = FEISHU_SENDER.prepare_cards([_LEGACY_CARD])
    assert isinstance(result, PreparedCards)
    assert "cards[0].header.title" in result.warnings
    assert result.cards[0]["body"]["elements"][0] == {"tag": "markdown", "content": "旧 lark_md 文本"}


def test_invalid_card_reports_errors() -> None:
    result = FEISHU_SENDER.prepare_cards([{"schema": "1.0", "body": {"elements": []}}])
    assert result.errors
    assert {"card_index", "path", "issue", "message"} <= set(result.errors[0].to_dict())


def test_feishu_card_targets_resolve_to_the_registered_sender() -> None:
    assert card_sender_for("feishu:chat:oc_abc123") is FEISHU_SENDER
    assert card_sender_for("feishu:user:ou_abc123") is FEISHU_SENDER
    assert card_sender_for("feishu:@me") is None
    assert card_sender_for("discord:channel:123456") is None
    assert card_sender_for("weixin:user:wx_1") is None
    assert card_sender_for("not-a-target") is None
    assert reports._target_allowed("feishu:chat:oc_abc123", outcome="cards") is True
    # Saved card targets stay canonical, as with the earlier regex.
    assert reports._target_allowed("feishu:oc_abc123", outcome="cards") is False
    assert reports._target_allowed("FEISHU:chat:oc_abc123", outcome="cards") is False


def test_native_card_items_take_the_sender_item_kind() -> None:
    payload = {
        "source": "automation_report",
        "content_kind": "cards",
        "content_sha256": "abc123",
        "expected_item_count": 1,
        "cards": [_MD_CARD],
    }
    items, err = reports.native_items_from_report_payload(payload, target="feishu:chat:oc_abc123")
    assert err is None and items is not None
    assert items[0]["kind"] == FEISHU_SENDER.card_item_kind == "feishu_card"
    assert reports.native_items_from_report_payload(payload) == (None, "invalid_target")


def test_feishu_off_has_no_enabled_senders_but_keeps_reading_card_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Switch off: nothing can send, but saved targets and cards read as before.

    Delivery is refused later by the existing channel capability gate.
    """
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "false")
    assert card_senders() == []
    assert card_sender_for("feishu:chat:oc_abc123") is None
    assert card_senders(enabled_only=False) == [FEISHU_SENDER]
    assert card_sender_for("feishu:chat:oc_abc123", enabled_only=False) is FEISHU_SENDER
    assert reports._target_allowed("feishu:chat:oc_abc123", outcome="cards") is True
    assert reports.report_card_sender() is FEISHU_SENDER
    payload = {
        "source": "automation_report",
        "content_kind": "cards",
        "content_sha256": "abc123",
        "expected_item_count": 1,
        "cards": [_MD_CARD],
    }
    items, err = reports.native_items_from_report_payload(payload, target="feishu:chat:oc_abc123")
    assert err is None and items is not None and items[0]["kind"] == "feishu_card"
    # A target no channel registers a card sender for is still refused.
    assert reports._target_allowed("discord:channel:123456", outcome="cards") is False
    assert reports.native_items_from_report_payload(
        payload, target="discord:channel:123456"
    ) == (None, "invalid_target")


class _FakeSender:
    platform = "discord"
    capability = CapabilityId.CHANNEL_DISCORD
    card_item_kind = "fake_card"

    def supports_cards(self, target: ChannelTarget) -> bool:
        return target.kind == "group"

    def prepare_cards(self, cards: Any) -> PreparedCards:
        return PreparedCards(cards=list(cards))

    def is_card(self, card: Any) -> bool:
        return True


FAKE_SENDER = _FakeSender()


def test_senders_load_from_the_capability_table(monkeypatch: pytest.MonkeyPatch) -> None:
    assert CAPABILITY_SPECS[CapabilityId.CHANNEL_FEISHU].card_sender == (
        "src.dalton.channels.feishu:SENDER"
    )
    assert [
        cap for cap, spec in CAPABILITY_SPECS.items() if spec.card_sender
    ] == [CapabilityId.CHANNEL_FEISHU]

    specs = dict(CAPABILITY_SPECS)
    specs[CapabilityId.CHANNEL_DISCORD] = dataclasses.replace(
        specs[CapabilityId.CHANNEL_DISCORD], card_sender=f"{__name__}:FAKE_SENDER"
    )
    monkeypatch.setattr(card_sender_mod, "CAPABILITY_SPECS", MappingProxyType(specs))
    assert card_senders() == [FEISHU_SENDER, FAKE_SENDER]
    assert card_sender_for("discord:channel:123456") is FAKE_SENDER
    assert card_sender_for("discord:user:123456") is None

    monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "false")
    assert card_senders() == [FEISHU_SENDER]


def test_core_files_do_not_import_a_channel_by_name() -> None:
    core_files = [
        "src/dalton/channels/card_sender.py",
        "src/dalton/database/automation_reports.py",
        "src/dalton/tools/automation_report_tools.py",
    ]
    for rel in core_files:
        text = (_REPO / rel).read_text(encoding="utf-8")
        assert "channels.feishu" not in text, rel
    assert "feishu" not in (_REPO / core_files[0]).read_text(encoding="utf-8").lower()


def _with_fake_second_sender(monkeypatch: pytest.MonkeyPatch) -> None:
    specs = dict(CAPABILITY_SPECS)
    specs[CapabilityId.CHANNEL_DISCORD] = dataclasses.replace(
        specs[CapabilityId.CHANNEL_DISCORD], card_sender=f"{__name__}:FAKE_SENDER"
    )
    monkeypatch.setattr(card_sender_mod, "CAPABILITY_SPECS", MappingProxyType(specs))


def test_second_sender_leaves_report_cards_on_the_first(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_fake_second_sender(monkeypatch)
    assert card_senders() == [FEISHU_SENDER, FAKE_SENDER]
    assert reports.report_card_sender() is FEISHU_SENDER

    cards, _count, bytes_sha, content_sha = _PARITY_CASES["legacy_fields"]
    prepared, err = reports.prepare_automation_report_content(
        profile="general-card-report",
        cards=FEISHU_SENDER.prepare_cards(cards).cards,
        failure_text=None,
    )
    assert err is None and prepared is not None
    stored = json.dumps(prepared["cards"], ensure_ascii=False, separators=(",", ":")).encode()
    assert hashlib.sha256(stored).hexdigest() == bytes_sha
    assert prepared["content_sha256"] == content_sha

    payload = {
        "source": "automation_report",
        "content_kind": "cards",
        "content_sha256": "abc123",
        "expected_item_count": 1,
        "cards": [_MD_CARD],
    }
    items, item_err = reports.native_items_from_report_payload(
        payload, target="feishu:chat:oc_abc123"
    )
    assert item_err is None and items is not None and items[0]["kind"] == "feishu_card"

    # The other channel has a card sender, but report cards are not in its format.
    assert reports._target_allowed("feishu:chat:oc_abc123", outcome="cards") is True
    assert reports._target_allowed("discord:channel:123456", outcome="cards") is False
    assert reports.native_items_from_report_payload(
        payload, target="discord:channel:123456"
    ) == (None, "invalid_target")
    parsed, profile_err = reports.parse_report_profile(
        {
            "report_profile": {
                "profile": "general-card-report",
                "report_targets": ["discord:channel:123456"],
            }
        }
    )
    assert parsed is None and profile_err == "profile_invalid"


def test_card_invalid_output_matches_pre_change_bytes() -> None:
    from src.dalton.tools import automation_report_tools as report_tools

    bad = [
        {"schema": "1.0", "body": {"elements": []}},
        {"schema": "2.0", "body": {"elements": [{"tag": "nope"}]}},
    ]
    errors = FEISHU_SENDER.prepare_cards(bad).errors
    assert len(errors) == 3
    out = report_tools._card_invalid(report_run_id="r-1", errors=errors)
    # Computed with the earlier summary helper from the Feishu validation module.
    assert hashlib.sha256(out.encode()).hexdigest() == (
        "b4e31ae46211d9ddd7c2da16c478c48ed5434a95606367b07b6c9e813d05b9cc"
    )
