"""Per-target permission check shared by report delivery and later card pushes.

Refusal codes below were recorded on the code before ``check_target_for_sender``
was extracted from ``precheck_report_profile_change``.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import pytest

from src.dalton.channel_targets import parse_channel_target
from src.dalton.channels.card_sender import GroupSenderDenial, TargetOption
from src.dalton.channels.feishu import SENDER as FEISHU_SENDER
from src.dalton.channels.feishu import membership as feishu_membership
from src.dalton.services import report_delivery as rd_svc

# Real functions, kept for specs after a test has patched the module.
_REAL_VERIFY = feishu_membership.verify_feishu_chat_member
_REAL_GET_OPEN_ID = feishu_membership.get_feishu_open_id_for_user

_ACTOR = "user-internal-1"
_OWN_DM = "feishu:user:ou_example_own_user"
_OTHER_DM = "feishu:user:ou_example_other_user"
_FEISHU_GROUP = "feishu:chat:oc_example_bound_group"
_FEISHU_GROUP_2 = "feishu:chat:oc_example_second_group"
_UNBOUND_GROUP = "feishu:chat:oc_example_unbound_group"
_DISCORD_CHAN = "discord:channel:123456789012345678"

_BINDINGS = [
    {
        "platform": "feishu",
        "chat_address": "feishu:oc_example_bound_group",
        "target": _FEISHU_GROUP,
        "chat_name": "Bound Group",
        "workspace_id": None,
    },
    {
        "platform": "feishu",
        "chat_address": "feishu:oc_example_second_group",
        "target": _FEISHU_GROUP_2,
        "chat_name": "Second Group",
        "workspace_id": None,
    },
    {
        "platform": "discord",
        "chat_address": "discord:channel:123456789012345678",
        "target": _DISCORD_CHAN,
        "chat_name": "Bound Channel",
        "workspace_id": None,
    },
]


def _auto() -> dict[str, Any]:
    return {
        "automation_id": str(uuid4()),
        "user_id": _ACTOR,
        "name": "Filing Watch",
        "instruction": "按 skills/dalton-daily-filing-alert/SKILL.md 运行。",
        "metadata": {},
        "config_version": 1,
    }


def _fns(
    monkeypatch: pytest.MonkeyPatch,
    *,
    tier: str = "internal",
    is_member: bool = True,
    member_err: str | None = None,
    open_id: str = "ou_example_own_user",
) -> dict[str, Any]:
    """Precheck keyword functions; also patches the Feishu account and membership lookups."""
    verify = create_autospec(_REAL_VERIFY, return_value=(is_member, member_err))
    get_open_id = create_autospec(_REAL_GET_OPEN_ID, return_value=open_id)
    monkeypatch.setattr(feishu_membership, "verify_feishu_chat_member", verify)
    monkeypatch.setattr(feishu_membership, "get_feishu_open_id_for_user", get_open_id)
    return {
        "get_tier_fn": create_autospec(rd_svc.get_user_tier, return_value=tier),
        "list_dm_identities_fn": create_autospec(
            rd_svc.list_caller_dm_identities,
            return_value=[{"platform": "feishu", "target": _OWN_DM}],
        ),
        "list_group_bindings_fn": create_autospec(
            rd_svc.list_authorized_group_bindings, return_value=list(_BINDINGS)
        ),
    }


async def _precheck_code(
    monkeypatch: pytest.MonkeyPatch, failure_targets: list[str], **fn_kwargs: Any
) -> str:
    with pytest.raises(rd_svc.ReportDeliveryError) as exc_info:
        await rd_svc.precheck_report_profile_change(
            _ACTOR,
            _auto(),
            {
                "profile": "daily-filing-alert",
                "report_targets": [_OWN_DM],
                "failure_targets": failure_targets,
            },
            **_fns(monkeypatch, **fn_kwargs),
        )
    return exc_info.value.code


@pytest.mark.asyncio
async def test_precheck_refusal_codes_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    mp = monkeypatch
    assert await _precheck_code(mp, [_FEISHU_GROUP], is_member=False) == "not_group_member"
    assert await _precheck_code(mp, [_FEISHU_GROUP], open_id="") == "feishu_not_bound"
    assert await _precheck_code(mp, [_DISCORD_CHAN]) == "admin_only_channel"
    assert await _precheck_code(mp, [_UNBOUND_GROUP]) == "unauthorized_group"
    assert await _precheck_code(mp, [_OTHER_DM]) == "dm_not_bound"
    assert await _precheck_code(mp, [_OTHER_DM], tier="admin") == "dm_not_bound"


@pytest.mark.asyncio
async def test_precheck_non_member_keeps_membership_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fns = _fns(monkeypatch, is_member=False, member_err="你不是该飞书群成员，无法将其设为报告发送对象")
    with pytest.raises(rd_svc.ReportDeliveryError) as exc_info:
        await rd_svc.precheck_report_profile_change(
            _ACTOR,
            _auto(),
            {
                "profile": "daily-filing-alert",
                "report_targets": [_OWN_DM],
                "failure_targets": [_FEISHU_GROUP],
            },
            **fns,
        )
    assert exc_info.value.code == "not_group_member"
    assert str(exc_info.value) == "你不是该飞书群成员，无法将其设为报告发送对象"
    feishu_membership.verify_feishu_chat_member.assert_awaited_once_with(
        "oc_example_bound_group", "ou_example_own_user"
    )


@pytest.mark.asyncio
async def test_precheck_member_and_admin_channel_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    res = await rd_svc.precheck_report_profile_change(
        _ACTOR,
        _auto(),
        {
            "profile": "daily-filing-alert",
            "report_targets": [_OWN_DM],
            "failure_targets": [_FEISHU_GROUP],
        },
        **_fns(monkeypatch),
    )
    assert res.group_targets == [_FEISHU_GROUP]
    assert res.target_labels[_FEISHU_GROUP] == f"Bound Group（群，{_FEISHU_GROUP}）"
    assert res.target_labels[_OWN_DM] == f"{_OWN_DM}（本人私信）"

    fns = _fns(monkeypatch, tier="admin")
    res_admin = await rd_svc.precheck_report_profile_change(
        _ACTOR,
        _auto(),
        {
            "profile": "daily-filing-alert",
            "report_targets": [_OWN_DM],
            "failure_targets": [_DISCORD_CHAN],
        },
        **fns,
    )
    assert res_admin.group_targets == [_DISCORD_CHAN]
    feishu_membership.verify_feishu_chat_member.assert_not_awaited()


@pytest.mark.asyncio
async def test_check_target_for_sender_defaults_owner_to_actor() -> None:
    ctx = rd_svc.TargetCheckContext(
        caller_tier="admin",
        caller_dm_set={_OWN_DM},
        owner_dm_set={_OWN_DM},
        bindings_by_target={b["target"]: b for b in _BINDINGS},
    )
    own = await rd_svc.check_target_for_sender(_ACTOR, _OWN_DM, context=ctx)
    assert own.kind == "dm" and own.caller_dm is True
    with pytest.raises(rd_svc.ReportDeliveryError) as exc_info:
        await rd_svc.check_target_for_sender(_ACTOR, _OTHER_DM, context=ctx)
    assert exc_info.value.code == "dm_not_bound"
    group = await rd_svc.check_target_for_sender(_ACTOR, _FEISHU_GROUP, context=ctx)
    assert group.kind == "group" and group.binding is not None


@pytest.mark.asyncio
async def test_precheck_looks_up_account_once_for_many_groups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fns = _fns(monkeypatch)
    get_open_id = create_autospec(
        _REAL_GET_OPEN_ID, side_effect=["ou_example_own_user", ""]
    )
    monkeypatch.setattr(feishu_membership, "get_feishu_open_id_for_user", get_open_id)
    res = await rd_svc.precheck_report_profile_change(
        _ACTOR,
        _auto(),
        {
            "profile": "daily-filing-alert",
            "report_targets": [_OWN_DM],
            "failure_targets": [_FEISHU_GROUP, _FEISHU_GROUP_2],
        },
        **fns,
    )
    assert res.group_targets == [_FEISHU_GROUP, _FEISHU_GROUP_2]
    get_open_id.assert_awaited_once_with(_ACTOR)
    assert feishu_membership.verify_feishu_chat_member.await_count == 2


@pytest.mark.asyncio
async def test_feishu_sender_group_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    target = parse_channel_target(_FEISHU_GROUP)
    assert target is not None
    _fns(monkeypatch, is_member=False, member_err=None)
    assert await FEISHU_SENDER.check_group_sender("", target) == GroupSenderDenial(
        code="feishu_not_bound",
        message="你尚未绑定飞书账号（open_id），无法核对飞书群成员资格。",
    )
    assert await FEISHU_SENDER.check_group_sender(
        "ou_example_own_user", target
    ) == GroupSenderDenial(
        code="not_group_member", message="你不是该飞书群成员，不能设置发送到此群。"
    )

    _fns(monkeypatch)
    assert await FEISHU_SENDER.member_identity(_ACTOR) == "ou_example_own_user"
    assert await FEISHU_SENDER.check_group_sender("ou_example_own_user", target) is None
    assert FEISHU_SENDER.group_label == "群"

    list_mock = create_autospec(
        rd_svc.list_authorized_group_bindings, return_value=[_BINDINGS[0]]
    )
    monkeypatch.setattr(rd_svc, "list_authorized_group_bindings", list_mock)
    assert await FEISHU_SENDER.list_group_targets() == [
        TargetOption(target=_FEISHU_GROUP, label="Bound Group", kind="group")
    ]
    list_mock.assert_awaited_once_with(platform="feishu")


@pytest.mark.asyncio
async def test_precheck_clearing_dynamic_profile_with_failing_provider_is_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton import bullbear_tickers

    def boom(*_args: object, **_kwargs: object) -> tuple[str, ...]:
        raise RuntimeError("tracker config unreadable")

    monkeypatch.setattr(bullbear_tickers, "bullbear_report_profiles", boom)
    auto = {
        **_auto(),
        "instruction": "完整读取并执行 dalton-bullbear-tracker/SKILL.md（跟踪 MSFT）",
        "metadata": {"report_profile": {"profile": "msft-tracker", "report_targets": [_OWN_DM]}},
    }
    with pytest.raises(rd_svc.ReportDeliveryError) as exc_info:
        await rd_svc.precheck_report_profile_change(
            _ACTOR, auto, None, **_fns(monkeypatch)
        )
    assert exc_info.value.code == "profiles_unavailable"
