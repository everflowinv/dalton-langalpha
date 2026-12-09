"""Regression cases for the seven parsers moved onto ``src.dalton.channel_targets`` in step 2.

Each ``_legacy_*`` function is the parser as it was before the move, copied
verbatim (regexes inlined). Every input in ``CORPUS`` must give the same result
as before, except the inputs listed in that call site's ``*_CHANGED`` table,
which spells out the new result (platform, kind and id) for each: the
shorthands, case, ``wechat`` alias and spaces the module accepts everywhere
(widened), and ids outside the gateway's length bounds or with characters no
platform id carries (narrowed).
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from src.dalton.channel_targets import normalize_channel_target
from src.dalton.database import channel_gateway as cg_mod
from src.dalton.database import data_task_notifications as dt_mod
from src.dalton.llm import model_prefs as prefs_mod
from src.dalton.llm import near_empty_reply as near_mod
from src.dalton.notify import dispatch as dispatch_mod
from src.dalton.services import execution_delivery_status as eds_mod
from src.dalton.services import personal_integration_guard as pig_mod
from src.dalton.services import report_delivery as rd_mod

_F128 = "a" * 128
_F129 = "a" * 129
_D32 = "9" * 32
_D33 = "9" * 33
_W256 = "x" * 256

CORPUS: list[str] = [
    # canonical forms
    "feishu:user:ou_abc",
    "feishu:chat:oc_abc",
    "discord:user:12345",
    "discord:channel:123456789012345678",
    "weixin:user:wx_alice@im.wechat",
    "weixin:user:a/b",
    "weixin:user:" + "x" * 255,
    "weixin:user:@me",
    "feishu:user:ou_" + _F128,
    "feishu:chat:oc_" + _F128,
    "discord:channel:" + _D32,
    "discord:user:" + _D32,
    # the sender's own DM
    "feishu:@me",
    "discord:@me",
    "weixin:@me",
    "FEISHU:@ME",
    "feishu:@ME",
    "wechat:@me",
    "feishu: @me",
    "telegram:@me",
    # wechat alias, case
    "wechat:user:wx_bob",
    "WeChat:User:wx_bob",
    "FEISHU:USER:ou_abc",
    "FEISHU:chat:oc_abc",
    # shorthands
    "oc_abc",
    "feishu:oc_abc",
    "feishu:ou_abc",
    "discord:123456",
    "feishu:group:oc_abc",
    "feishu:channel:oc_abc",
    "discord:chat:123456",
    "discord:group:123456",
    # spaces
    "  feishu:chat:oc_abc \n",
    "discord: 123456",
    "wechat:user: wx_alice",
    "feishu:user: ou_abc",
    "feishu: oc_room",
    "discord:user: 123456",
    # refused by the module
    "",
    "   ",
    "feishu",
    "feishu:",
    "feishu:user:",
    "feishu:user:@me",
    "discord:user:@me",
    "feishu:user:oc_wrong_prefix",
    "feishu:chat:ou_wrong_prefix",
    "feishu:chat:not_oc",
    "feishu:chat:oc_",
    "feishu:chat:oc_a",
    "feishu:chat:oc_ab",
    "feishu:user:ou_ab",
    "feishu:chat:oc_" + _F129,
    "feishu:chat:oc_a b",
    "feishu:oc_ab",
    "discord:channel:1",
    "discord:channel:1234",
    "discord:user:123",
    "discord:user:1234",
    "discord:channel:" + _D33,
    "discord:channel:abc",
    "discord:user:12a45",
    "discord:channel:١٢٣٤٥",
    "discord:abc",
    "discord:1234",
    "discord:123456:thread:999",
    "weixin:user:has space",
    "weixin:user:extra:colon",
    "weixin:user:" + _W256,
    "weixin:user:bad\x01ctl",
    "weixin:user:wx\u200b",
    "weixin:user:bad\x00nul",
    "weixin:chat:room",
    "weixin:foo",
    "weixin:dm:wx_alice",
    "slack:channel:123456",
    "slack:user:U123",
    "slack:@me",
    "ou_abc",
    "123456",
    "feishu:user:ou_abc:extra",
    "feishu:ou_abc:topic:t1",
]


def _compare(changed: dict[Any, Any], cases: list[Any], old_fn, new_fn) -> None:
    """Every case gives the old result, except those in ``changed``, which give the listed one."""
    for case in cases:
        args = case if isinstance(case, tuple) else (case,)
        old = old_fn(*args)
        new = new_fn(*args)
        if case in changed:
            assert old != changed[case], ("listed as changed but unchanged", case, old)
            assert new == changed[case], (case, old, new)
        else:
            assert new == old, (case, old, new)


# ---------------------------------------------------------------------------
# report_delivery.parse_delivery_target / _binding_to_notify_target (strict)
# ---------------------------------------------------------------------------

_RD_DISCORD_ID = re.compile(r"^\d+$")
_RD_FEISHU_CHAT_ID = re.compile(r"^oc_[A-Za-z0-9_-]+$")
_RD_FEISHU_USER_ID = re.compile(r"^ou_[A-Za-z0-9_-]+$")


def _legacy_parse_delivery_target(raw_target):
    cleaned = str(raw_target or "").strip()
    if not cleaned:
        return None
    if cleaned.startswith("feishu:oc_"):
        cleaned = f"feishu:chat:{cleaned[len('feishu:'):]}"
    elif _RD_FEISHU_CHAT_ID.fullmatch(cleaned):
        cleaned = f"feishu:chat:{cleaned}"
    if cleaned.startswith("feishu:chat:"):
        ident = cleaned[len("feishu:chat:") :]
        if not _RD_FEISHU_CHAT_ID.fullmatch(ident):
            return None
        return cleaned, "feishu", "group", ident
    if cleaned.startswith("feishu:user:"):
        ident = cleaned[len("feishu:user:") :]
        if not _RD_FEISHU_USER_ID.fullmatch(ident):
            return None
        return cleaned, "feishu", "dm", ident
    if cleaned.startswith("discord:channel:"):
        ident = cleaned[len("discord:channel:") :]
        if not _RD_DISCORD_ID.fullmatch(ident):
            return None
        return cleaned, "discord", "group", ident
    if cleaned.startswith("discord:user:"):
        ident = cleaned[len("discord:user:") :]
        if not _RD_DISCORD_ID.fullmatch(ident):
            return None
        return cleaned, "discord", "dm", ident
    if cleaned.startswith("weixin:user:"):
        ident = cleaned[len("weixin:user:") :]
        if not ident or len(ident) > 255 or any(ch.isspace() for ch in ident) or ":" in ident:
            return None
        return cleaned, "weixin", "dm", ident
    return None


def _new_parse_delivery_target(raw_target):
    try:
        return rd_mod.parse_delivery_target(raw_target)
    except rd_mod.ReportDeliveryError as exc:
        assert exc.code == "invalid_target"
        return None


def _legacy_binding_to_notify_target(platform, chat_address):
    plat = str(platform or "").strip().lower()
    addr = str(chat_address or "").strip()
    if plat == "feishu":
        if addr.startswith("feishu:chat:"):
            return addr
        if addr.startswith("feishu:"):
            ident = addr[len("feishu:") :]
            if _RD_FEISHU_CHAT_ID.fullmatch(ident):
                return f"feishu:chat:{ident}"
    elif plat == "discord":
        if addr.startswith("discord:channel:"):
            return addr
        if addr.startswith("discord:"):
            ident = addr[len("discord:") :]
            if _RD_DISCORD_ID.fullmatch(ident):
                return f"discord:channel:{ident}"
    return None


# Widened: wechat alias, case, shorthands, spaces. Narrowed: ids outside the
# gateway bounds, non-ASCII digits, Weixin ids with control/invisible characters.
PARSE_DELIVERY_CHANGED: dict[Any, Any] = {
    "wechat:user:wx_bob": ("weixin:user:wx_bob", "weixin", "dm", "wx_bob"),
    "WeChat:User:wx_bob": ("weixin:user:wx_bob", "weixin", "dm", "wx_bob"),
    "FEISHU:USER:ou_abc": ("feishu:user:ou_abc", "feishu", "dm", "ou_abc"),
    "FEISHU:chat:oc_abc": ("feishu:chat:oc_abc", "feishu", "group", "oc_abc"),
    "feishu:ou_abc": ("feishu:user:ou_abc", "feishu", "dm", "ou_abc"),
    "discord:123456": ("discord:channel:123456", "discord", "group", "123456"),
    "feishu:group:oc_abc": ("feishu:chat:oc_abc", "feishu", "group", "oc_abc"),
    "feishu:channel:oc_abc": ("feishu:chat:oc_abc", "feishu", "group", "oc_abc"),
    "discord:chat:123456": ("discord:channel:123456", "discord", "group", "123456"),
    "discord:group:123456": ("discord:channel:123456", "discord", "group", "123456"),
    "discord: 123456": ("discord:channel:123456", "discord", "group", "123456"),
    "wechat:user: wx_alice": ("weixin:user:wx_alice", "weixin", "dm", "wx_alice"),
    "feishu:user: ou_abc": ("feishu:user:ou_abc", "feishu", "dm", "ou_abc"),
    "feishu: oc_room": ("feishu:chat:oc_room", "feishu", "group", "oc_room"),
    "discord:user: 123456": ("discord:user:123456", "discord", "dm", "123456"),
    "feishu:chat:oc_a": None,
    "feishu:chat:oc_ab": None,
    "feishu:user:ou_ab": None,
    "feishu:chat:oc_" + _F129: None,
    "feishu:oc_ab": None,
    "discord:channel:1": None,
    "discord:channel:1234": None,
    "discord:user:123": None,
    "discord:user:1234": None,
    "discord:channel:" + _D33: None,
    "discord:channel:١٢٣٤٥": None,
    "weixin:user:bad\x01ctl": None,
    "weixin:user:wx\u200b": None,
    "weixin:user:bad\x00nul": None,
}
# Widened: case, bare oc_, group/channel words, spaces. Narrowed: a
# ``feishu:chat:`` / ``discord:channel:`` address used to pass through unchecked.
BINDING_CHANGED: dict[Any, Any] = {
    ("feishu", "FEISHU:chat:oc_abc"): "feishu:chat:oc_abc",
    ("feishu", "oc_abc"): "feishu:chat:oc_abc",
    ("feishu", "feishu:group:oc_abc"): "feishu:chat:oc_abc",
    ("feishu", "feishu:channel:oc_abc"): "feishu:chat:oc_abc",
    ("feishu", "feishu: oc_room"): "feishu:chat:oc_room",
    ("feishu", "feishu:chat:ou_wrong_prefix"): None,
    ("feishu", "feishu:chat:not_oc"): None,
    ("feishu", "feishu:chat:oc_"): None,
    ("feishu", "feishu:chat:oc_a"): None,
    ("feishu", "feishu:chat:oc_ab"): None,
    ("feishu", "feishu:chat:oc_" + _F129): None,
    ("feishu", "feishu:chat:oc_a b"): None,
    ("feishu", "feishu:oc_ab"): None,
    ("discord", "discord:chat:123456"): "discord:channel:123456",
    ("discord", "discord:group:123456"): "discord:channel:123456",
    ("discord", "discord: 123456"): "discord:channel:123456",
    ("discord", "discord:channel:1"): None,
    ("discord", "discord:channel:1234"): None,
    ("discord", "discord:channel:" + _D33): None,
    ("discord", "discord:channel:abc"): None,
    ("discord", "discord:channel:١٢٣٤٥"): None,
    ("discord", "discord:1234"): None,
}

_PLATFORMS = ("feishu", "discord", "weixin")
BINDING_CASES = [(plat, raw) for plat in _PLATFORMS for raw in CORPUS] + [
    ("discord", "discord:1/123456789012345678"),
    ("feishu", "feishu:chat:oc_room_1"),
    ("discord", "discord:channel:123456789012345678"),
]


def test_parse_delivery_target_regression() -> None:
    _compare(PARSE_DELIVERY_CHANGED, CORPUS, _legacy_parse_delivery_target, _new_parse_delivery_target)


def test_binding_to_notify_target_regression() -> None:
    _compare(BINDING_CHANGED, BINDING_CASES, _legacy_binding_to_notify_target, rd_mod._binding_to_notify_target)


def test_parse_delivery_target_error_messages_name_the_platform() -> None:
    with pytest.raises(rd_mod.ReportDeliveryError, match="飞书群"):
        rd_mod.parse_delivery_target("feishu:chat:not_oc")
    with pytest.raises(rd_mod.ReportDeliveryError, match="Discord 私信"):
        rd_mod.parse_delivery_target("discord:user:abc")
    with pytest.raises(rd_mod.ReportDeliveryError, match="暂不支持"):
        rd_mod.parse_delivery_target("feishu:@me")
    with pytest.raises(rd_mod.ReportDeliveryError, match="不能为空"):
        rd_mod.parse_delivery_target("  ")


# ---------------------------------------------------------------------------
# data_task_notifications._parse_requested_notify_target (strict)
# ---------------------------------------------------------------------------

_DT_FEISHU_CHAT = re.compile(r"^oc_[A-Za-z0-9_-]{3,128}$")
_DT_FEISHU_OPEN = re.compile(r"^ou_[A-Za-z0-9_-]{3,128}$")
_DT_DISCORD = re.compile(r"^[0-9]{5,32}$")
_DT_WEIXIN = re.compile(r"^[^\s:]{1,255}$")


def _legacy_parse_requested_notify_target(raw_target):
    cleaned = str(raw_target or "").strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return None
    if "://" in cleaned or "/" in cleaned or "\\" in cleaned or "\x00" in cleaned:
        return None
    parts = cleaned.split(":")
    if len(parts) < 2:
        return None
    platform = parts[0].strip().lower()
    if platform not in {"feishu", "discord", "weixin"}:
        return None
    if len(parts) == 2:
        second = parts[1].strip()
        if second == "@me":
            return (platform, "dm", "@me")
        if platform == "feishu" and _DT_FEISHU_CHAT.match(second):
            return ("feishu", "group", second)
        if platform == "discord" and _DT_DISCORD.match(second):
            return ("discord", "group", second)
        return None
    if len(parts) == 3:
        subkind = parts[1].strip().lower()
        ident = parts[2].strip()
        if subkind == "user":
            if platform == "feishu" and _DT_FEISHU_OPEN.match(ident):
                return ("feishu", "dm", ident)
            if platform == "discord" and _DT_DISCORD.match(ident):
                return ("discord", "dm", ident)
            if platform == "weixin" and _DT_WEIXIN.match(ident):
                return ("weixin", "dm", ident)
            return None
        if subkind in ("chat", "channel", "group"):
            if platform == "feishu" and _DT_FEISHU_CHAT.match(ident):
                return ("feishu", "group", ident)
            if platform == "discord" and _DT_DISCORD.match(ident):
                return ("discord", "group", ident)
            return None
    return None


# Widened: @me in any case, wechat alias, bare oc_, feishu:ou_. Narrowed:
# Weixin ids with control/invisible characters.
DATA_TASK_CHANGED: dict[Any, Any] = {
    "FEISHU:@ME": ("feishu", "dm", "@me"),
    "feishu:@ME": ("feishu", "dm", "@me"),
    "wechat:@me": ("weixin", "dm", "@me"),
    "wechat:user:wx_bob": ("weixin", "dm", "wx_bob"),
    "WeChat:User:wx_bob": ("weixin", "dm", "wx_bob"),
    "oc_abc": ("feishu", "group", "oc_abc"),
    "feishu:ou_abc": ("feishu", "dm", "ou_abc"),
    "weixin:user:bad\x01ctl": None,
    "weixin:user:wx\u200b": None,
}


def test_data_task_parse_requested_notify_target_regression() -> None:
    _compare(
        DATA_TASK_CHANGED,
        CORPUS,
        _legacy_parse_requested_notify_target,
        dt_mod._parse_requested_notify_target,
    )


# ---------------------------------------------------------------------------
# model_prefs target checks (canonical form only)
# ---------------------------------------------------------------------------

_MP_FEISHU_USER = re.compile(r"^feishu:user:ou_[A-Za-z0-9_-]+$")
_MP_FEISHU_CHAT = re.compile(r"^feishu:chat:oc_[A-Za-z0-9_-]+$")
_MP_DISCORD_USER = re.compile(r"^discord:user:[0-9]+$")
_MP_DISCORD_CHANNEL = re.compile(r"^discord:channel:[0-9]{5,32}$")
_MP_WEIXIN_USER = re.compile(r"^weixin:user:[^\s:]{1,255}$")


def _legacy_prefs(target):
    """``(notify, chat, discord_channel, weixin_user, personal)`` as the old helpers answered."""
    if not isinstance(target, str):
        return (False, False, False, False, False)
    cleaned = target.strip()
    notify = bool(
        _MP_FEISHU_USER.match(cleaned)
        or _MP_FEISHU_CHAT.match(cleaned)
        or _MP_DISCORD_USER.match(cleaned)
        or _MP_DISCORD_CHANNEL.match(cleaned)
        or _MP_WEIXIN_USER.match(cleaned)
    )
    chat = bool(_MP_FEISHU_CHAT.match(cleaned))
    channel = bool(_MP_DISCORD_CHANNEL.match(cleaned))
    weixin = bool(_MP_WEIXIN_USER.match(cleaned))
    return (notify, chat, channel, weixin, notify and not (chat or channel))


def _new_prefs(target):
    return (
        prefs_mod.is_valid_dalton_notify_target(target),
        prefs_mod.is_dalton_chat_target(target),
        prefs_mod.is_dalton_discord_channel_target(target),
        prefs_mod.is_dalton_weixin_user_target(target),
        prefs_mod.is_valid_dalton_personal_target(target),
    )


# Canonical form only, as before. Narrowed: ids outside the gateway bounds and
# Weixin ids with control/invisible characters.
PREFS_CHANGED: dict[Any, Any] = {
    "feishu:chat:oc_a": (False, False, False, False, False),
    "feishu:chat:oc_ab": (False, False, False, False, False),
    "feishu:user:ou_ab": (False, False, False, False, False),
    "feishu:chat:oc_" + _F129: (False, False, False, False, False),
    "discord:user:123": (False, False, False, False, False),
    "discord:user:1234": (False, False, False, False, False),
    "weixin:user:bad\x01ctl": (False, False, False, False, False),
    "weixin:user:wx\u200b": (False, False, False, False, False),
    "weixin:user:bad\x00nul": (False, False, False, False, False),
}


def test_model_prefs_target_checks_regression() -> None:
    _compare(PREFS_CHANGED, [*CORPUS, None, 123], _legacy_prefs, _new_prefs)


# ---------------------------------------------------------------------------
# dispatch personal / group classification (lenient, keeps its fallback)
# ---------------------------------------------------------------------------


def _legacy_is_personal(raw_target):
    cleaned = (raw_target or "").strip()
    if not cleaned:
        return False
    if _legacy_prefs(cleaned)[4]:
        return True
    lowered = cleaned.lower()
    return (
        lowered.startswith("feishu:user:")
        or lowered.startswith("discord:user:")
        or lowered.startswith("weixin:user:")
        or lowered.endswith(":@me")
    )


def _legacy_is_group(raw_target):
    cleaned = (raw_target or "").strip()
    if not cleaned or _legacy_is_personal(cleaned):
        return False
    prefs = _legacy_prefs(cleaned)
    if prefs[1] or prefs[2]:
        return True
    lowered = cleaned.lower()
    if lowered.startswith("feishu:chat:") or lowered.startswith("discord:channel:"):
        return True
    return ":" in cleaned


def _legacy_dispatch(raw):
    return (_legacy_is_personal(raw), _legacy_is_group(raw))


def _new_dispatch(raw):
    return (dispatch_mod._is_personal_dm_notify_target(raw), dispatch_mod._is_group_notify_target(raw))


# DM shorthands (wechat alias, feishu:ou_, a spaced @me) used to count as groups.
DISPATCH_CHANGED: dict[Any, Any] = {
    "feishu: @me": (True, False),
    "wechat:user:wx_bob": (True, False),
    "WeChat:User:wx_bob": (True, False),
    "oc_abc": (False, True),
    "feishu:ou_abc": (True, False),
    "wechat:user: wx_alice": (True, False),
}


def test_dispatch_target_classification_regression() -> None:
    _compare(DISPATCH_CHANGED, CORPUS, _legacy_dispatch, _new_dispatch)


# ---------------------------------------------------------------------------
# execution_delivery_status._parse_normalized_target (lenient, keeps "raw")
# ---------------------------------------------------------------------------

_EDS_FEISHU_OPEN = re.compile(r"^ou_[A-Za-z0-9_-]+$")
_EDS_FEISHU_CHAT = re.compile(r"^oc_[A-Za-z0-9_-]+$")
_EDS_DISCORD = re.compile(r"^[0-9]{5,32}$")


def _legacy_parse_normalized_target(raw_target, fallback_channel=None):
    cleaned = str(raw_target or "").strip()
    if not cleaned:
        return None
    parts = cleaned.split(":")
    if len(parts) == 1:
        platform = str(fallback_channel or "").strip().lower()
        if not platform:
            return None
        ident = parts[0].strip()
        if not ident:
            return None
        if ident == "@me":
            return (platform, "dm", "@me")
        if platform == "feishu" and _EDS_FEISHU_OPEN.match(ident):
            return ("feishu", "dm", ident)
        if platform == "feishu" and _EDS_FEISHU_CHAT.match(ident):
            return ("feishu", "group", ident)
        if platform == "discord" and _EDS_DISCORD.match(ident):
            return ("discord", "group", ident)
        return (platform, "raw", ident)
    platform = parts[0].strip().lower()
    if not platform:
        return None
    if len(parts) == 2:
        second = parts[1].strip()
        if not second:
            return None
        if second == "@me":
            return (platform, "dm", "@me")
        if platform == "feishu" and _EDS_FEISHU_OPEN.match(second):
            return ("feishu", "dm", second)
        if platform == "feishu" and _EDS_FEISHU_CHAT.match(second):
            return ("feishu", "group", second)
        if platform == "discord" and _EDS_DISCORD.match(second):
            return ("discord", "group", second)
        return (platform, "raw", second)
    subkind = parts[1].strip().lower()
    ident = ":".join(parts[2:]).strip()
    if not ident:
        return None
    if subkind == "user":
        return (platform, "dm", ident)
    if subkind in ("chat", "channel", "group"):
        return (platform, "group", ident)
    return (platform, "raw", ":".join(parts[1:]).strip())


# The fallback channel only applies to a target with no colon.
EDS_CASES = [(raw, None) for raw in CORPUS] + [
    (raw, fb) for fb in ("feishu", "discord", "weixin") for raw in CORPUS if ":" not in raw
] + [
    ("ou_abc", "feishu"),
    ("oc_abc", "feishu"),
    ("123456", "discord"),
    ("@me", "weixin"),
    ("@me", "slack"),
    ("1234", "discord"),
    ("oc_ab", "feishu"),
]
# wechat now reads as weixin and @me in any case as the own DM; a Feishu
# shorthand id below the gateway bounds is "raw" now.
EDS_CHANGED: dict[Any, Any] = {
    ("FEISHU:@ME", None): ("feishu", "dm", "@me"),
    ("feishu:@ME", None): ("feishu", "dm", "@me"),
    ("wechat:@me", None): ("weixin", "dm", "@me"),
    ("wechat:user:wx_bob", None): ("weixin", "dm", "wx_bob"),
    ("WeChat:User:wx_bob", None): ("weixin", "dm", "wx_bob"),
    ("wechat:user: wx_alice", None): ("weixin", "dm", "wx_alice"),
    ("feishu:oc_ab", None): ("feishu", "raw", "oc_ab"),
    ("oc_ab", "feishu"): ("feishu", "raw", "oc_ab"),
}


def test_execution_delivery_status_parse_regression() -> None:
    _compare(EDS_CHANGED, EDS_CASES, _legacy_parse_normalized_target, eds_mod._parse_normalized_target)


# ---------------------------------------------------------------------------
# personal_integration_guard._parse_dm_notify_target
# ---------------------------------------------------------------------------


def _legacy_parse_dm_notify_target(target):
    cleaned = str(target or "").strip()
    parts = cleaned.split(":", 2)
    if len(parts) != 3:
        return None
    platform, kind, recipient = parts[0].strip().lower(), parts[1].strip().lower(), parts[2].strip()
    if kind != "user" or not recipient:
        return None
    if platform not in ("feishu", "discord", "weixin"):
        return None
    return platform, recipient


# Widened: wechat alias, feishu:ou_. Narrowed: ids no platform carries
# (the binding lookup never matched them).
PIG_CHANGED: dict[Any, Any] = {
    "wechat:user:wx_bob": ("weixin", "wx_bob"),
    "WeChat:User:wx_bob": ("weixin", "wx_bob"),
    "feishu:ou_abc": ("feishu", "ou_abc"),
    "wechat:user: wx_alice": ("weixin", "wx_alice"),
    "feishu:user:@me": None,
    "discord:user:@me": None,
    "feishu:user:oc_wrong_prefix": None,
    "feishu:user:ou_ab": None,
    "discord:user:123": None,
    "discord:user:1234": None,
    "discord:user:12a45": None,
    "weixin:user:has space": None,
    "weixin:user:extra:colon": None,
    "weixin:user:" + _W256: None,
    "weixin:user:bad\x01ctl": None,
    "weixin:user:wx\u200b": None,
    "weixin:user:bad\x00nul": None,
    "feishu:user:ou_abc:extra": None,
}


def test_personal_integration_guard_parse_regression() -> None:
    _compare(PIG_CHANGED, CORPUS, _legacy_parse_dm_notify_target, pig_mod._parse_dm_notify_target)


# ---------------------------------------------------------------------------
# near_empty_reply._normalize_send_target (a dedup key: only equality matters)
# ---------------------------------------------------------------------------


def _legacy_normalize_send_target(target):
    if not isinstance(target, str):
        return ""
    return target.strip().lower()


def test_near_empty_send_target_key_only_merges_more() -> None:
    """Two targets that shared a key before still do; the pairs that now share one are listed."""
    cases = [*CORPUS, "feishu:user:OU_abc", "feishu:chat:oc_ABC", "discord:channel:123456"]
    merged = 0
    for a in cases:
        for b in cases:
            if a >= b:
                continue
            old_same = _legacy_normalize_send_target(a) == _legacy_normalize_send_target(b)
            new_same = near_mod._normalize_send_target(a) == near_mod._normalize_send_target(b)
            if old_same:
                assert new_same, (a, b)
            elif new_same:
                # Newly merged only when both name the same target.
                target = normalize_channel_target(a.strip().lower())
                assert target is not None, (a, b)
                assert target == normalize_channel_target(b.strip().lower()), (a, b)
                merged += 1
    assert merged > 0
    assert near_mod._normalize_send_target(None) == ""


# ---------------------------------------------------------------------------
# channel_gateway._is_bt2_dm_address (lenient, keeps its fallback)
# ---------------------------------------------------------------------------


def _legacy_is_bt2_dm_address(platform, address, pinned_recipient=None):
    if cg_mod._is_dm_address(platform, address):
        return True
    cleaned_plat = str(platform or "").strip().lower()
    cleaned_addr = str(address or "").strip()
    cleaned_pinned = str(pinned_recipient or "").strip()
    if cleaned_plat == "feishu":
        if cleaned_addr.startswith("feishu:user:") and len(cleaned_addr) > len("feishu:user:"):
            return True
        if cleaned_pinned and cleaned_addr == f"feishu:{cleaned_pinned}":
            return True
        if cleaned_addr.startswith("feishu:ou_"):
            return True
    elif cleaned_plat == "discord":
        if cleaned_addr.startswith("discord:user:") and len(cleaned_addr) > len("discord:user:"):
            return True
    return False


BT2_CASES = [(plat, raw) for plat in _PLATFORMS for raw in CORPUS] + [
    ("feishu", "feishu:pinned_x", "pinned_x"),
    ("feishu", "feishu:oc_abc", "oc_abc"),
    ("feishu", "feishu:ou_abc", "ou_other"),
    ("weixin", "weixin:dm:wx_alice"),
]
# Unchanged: the claim keeps the exact-address contract that the send-time check uses.
BT2_CHANGED: dict[Any, Any] = {}


def test_bt2_dm_address_regression() -> None:
    _compare(BT2_CHANGED, BT2_CASES, _legacy_is_bt2_dm_address, cg_mod._is_bt2_dm_address)
