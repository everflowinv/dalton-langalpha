"""Regression cases for ``src.dalton.channel_targets`` and the callers moved onto it.

The ``_legacy_*`` functions are the parsers as they were before the move, copied
verbatim (regexes inlined), so every input they accepted is checked to give the
same result now. Inputs they refused may now parse, but only those listed in
``WIDENED``, each checked for its platform, kind and id; inputs they accepted
and now refuse are listed in ``NARROWED``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from src.dalton import ops_notify_targets as ops_mod
from src.dalton.channel_targets import (
    ChannelTarget,
    normalize_channel_target,
    parse_channel_target,
)
from src.dalton.database import automation_notifications as auto_mod
from src.dalton.database import automation_reports as reports_mod
from src.dalton.database import failure_notice_claims as claims_mod
from src.dalton.notify import failure_receipts as receipts_mod

# ---------------------------------------------------------------------------
# Module rules
# ---------------------------------------------------------------------------

_FEISHU_MAX = "a" * 128
_DISCORD_MAX = "9" * 32

ACCEPTED: list[tuple[str, ChannelTarget, str]] = [
    # canonical forms
    ("feishu:user:ou_abc", ChannelTarget("feishu", "dm", "ou_abc"), "feishu:user:ou_abc"),
    ("feishu:chat:oc_abc", ChannelTarget("feishu", "group", "oc_abc"), "feishu:chat:oc_abc"),
    ("discord:user:12345", ChannelTarget("discord", "dm", "12345"), "discord:user:12345"),
    (
        "discord:channel:123456789012345678",
        ChannelTarget("discord", "group", "123456789012345678"),
        "discord:channel:123456789012345678",
    ),
    (
        "weixin:user:wx_alice@im.wechat",
        ChannelTarget("weixin", "dm", "wx_alice@im.wechat"),
        "weixin:user:wx_alice@im.wechat",
    ),
    ("weixin:user:a/b", ChannelTarget("weixin", "dm", "a/b"), "weixin:user:a/b"),
    ("weixin:user:" + "x" * 255, ChannelTarget("weixin", "dm", "x" * 255), "weixin:user:" + "x" * 255),
    # an explicit Weixin id spelled "@me" is an ordinary id, not the sender's own DM
    ("weixin:user:@me", ChannelTarget("weixin", "dm", "@me"), "weixin:user:@me"),
    # length bounds shared with the gateway: Feishu 3-128 after the prefix, Discord 5-32
    ("feishu:user:ou_" + _FEISHU_MAX, ChannelTarget("feishu", "dm", "ou_" + _FEISHU_MAX), "feishu:user:ou_" + _FEISHU_MAX),
    ("feishu:chat:oc_" + _FEISHU_MAX, ChannelTarget("feishu", "group", "oc_" + _FEISHU_MAX), "feishu:chat:oc_" + _FEISHU_MAX),
    ("discord:channel:" + _DISCORD_MAX, ChannelTarget("discord", "group", _DISCORD_MAX), "discord:channel:" + _DISCORD_MAX),
    ("discord:user:" + _DISCORD_MAX, ChannelTarget("discord", "dm", _DISCORD_MAX), "discord:user:" + _DISCORD_MAX),
    # the sender's own DM
    ("feishu:@me", ChannelTarget("feishu", "dm", "@me", is_self=True), "feishu:@me"),
    ("discord:@me", ChannelTarget("discord", "dm", "@me", is_self=True), "discord:@me"),
    ("weixin:@me", ChannelTarget("weixin", "dm", "@me", is_self=True), "weixin:@me"),
    ("FEISHU:@ME", ChannelTarget("feishu", "dm", "@me", is_self=True), "feishu:@me"),
    ("wechat:@me", ChannelTarget("weixin", "dm", "@me", is_self=True), "weixin:@me"),
    # wechat alias
    ("wechat:user:wx_bob", ChannelTarget("weixin", "dm", "wx_bob"), "weixin:user:wx_bob"),
    ("WeChat:User:wx_bob", ChannelTarget("weixin", "dm", "wx_bob"), "weixin:user:wx_bob"),
    # shorthands
    ("oc_abc", ChannelTarget("feishu", "group", "oc_abc"), "feishu:chat:oc_abc"),
    ("feishu:oc_abc", ChannelTarget("feishu", "group", "oc_abc"), "feishu:chat:oc_abc"),
    ("feishu:ou_abc", ChannelTarget("feishu", "dm", "ou_abc"), "feishu:user:ou_abc"),
    ("discord:123456", ChannelTarget("discord", "group", "123456"), "discord:channel:123456"),
    ("FEISHU:USER:ou_abc", ChannelTarget("feishu", "dm", "ou_abc"), "feishu:user:ou_abc"),
    ("feishu:group:oc_abc", ChannelTarget("feishu", "group", "oc_abc"), "feishu:chat:oc_abc"),
    ("feishu:channel:oc_abc", ChannelTarget("feishu", "group", "oc_abc"), "feishu:chat:oc_abc"),
    ("discord:chat:123456", ChannelTarget("discord", "group", "123456"), "discord:channel:123456"),
    ("discord:group:123456", ChannelTarget("discord", "group", "123456"), "discord:channel:123456"),
    # spaces around the whole string and around each part
    ("  feishu:chat:oc_abc \n", ChannelTarget("feishu", "group", "oc_abc"), "feishu:chat:oc_abc"),
    ("discord: 123456", ChannelTarget("discord", "group", "123456"), "discord:channel:123456"),
    ("wechat:user: wx_alice", ChannelTarget("weixin", "dm", "wx_alice"), "weixin:user:wx_alice"),
    ("feishu:user: ou_abc", ChannelTarget("feishu", "dm", "ou_abc"), "feishu:user:ou_abc"),
    ("feishu: oc_room", ChannelTarget("feishu", "group", "oc_room"), "feishu:chat:oc_room"),
]
EXPECTED = {raw: target for raw, target, _ in ACCEPTED}


@pytest.mark.parametrize(("raw", "expected", "canonical"), ACCEPTED)
def test_accepted_formats(raw: str, expected: ChannelTarget, canonical: str) -> None:
    assert parse_channel_target(raw) == expected
    assert normalize_channel_target(raw) == canonical
    # The canonical form parses to the same target.
    assert parse_channel_target(canonical) == expected


REJECTED = [
    None,
    123,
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
    "feishu:chat:oc_" + "a" * 129,
    "feishu:chat:oc_a b",
    "feishu:chat:oc_example\nops",
    "discord:channel:1",
    "discord:channel:1234",
    "discord:user:123",
    "discord:user:1234",
    "discord:channel:" + "9" * 33,
    "discord:channel:abc",
    "discord:user:12a45",
    "discord:channel:١٢٣٤٥",
    "discord:abc",
    "discord:1234",
    "weixin:user:has space",
    "weixin:user:extra:colon",
    "weixin:user:" + "x" * 256,
    "weixin:user:bad\x00nul",
    "weixin:user:bad\x01ctl",
    "weixin:user:wx\u200b",
    "weixin:chat:room",
    "weixin:foo",
    "weixin:dm:wx_alice",
    "slack:channel:123456",
    "slack:@me",
    "ou_abc",
    "123456",
    "feishu:user:ou_abc:extra",
]


@pytest.mark.parametrize("raw", REJECTED)
def test_rejected_formats(raw: object) -> None:
    assert parse_channel_target(raw) is None
    assert normalize_channel_target(raw) is None


# ---------------------------------------------------------------------------
# Callers: same result as before for everything they accepted.
# ---------------------------------------------------------------------------

_A_FEISHU_USER = re.compile(r"^feishu:user:(ou_[A-Za-z0-9_-]+)$")
_A_FEISHU_CHAT = re.compile(r"^feishu:chat:(oc_[A-Za-z0-9_-]+)$")
_A_DISCORD_USER = re.compile(r"^discord:user:([0-9]+)$")
_A_DISCORD_CHANNEL = re.compile(r"^discord:channel:([0-9]{5,32})$")
_A_WEIXIN_USER = re.compile(r"^weixin:user:([^\s:]{1,255})$")
_C_FEISHU_CHAT = re.compile(r"^feishu:chat:(oc_[A-Za-z0-9_-]{3,128})$")
_O_FEISHU_CHAT = re.compile(r"^feishu:chat:oc_[A-Za-z0-9_-]{3,128}$")
_O_FEISHU_USER = re.compile(r"^feishu:user:ou_[A-Za-z0-9_-]{3,128}$")
_O_DISCORD_CHANNEL = re.compile(r"^discord:channel:[0-9]{5,32}$")
_O_DISCORD_USER = re.compile(r"^discord:user:[0-9]{5,32}$")
_O_WEIXIN_USER = re.compile(r"^weixin:user:[^\s:]{1,255}$")


def _legacy_auto_parse_target(target):
    cleaned = (target or "").strip()
    m = _A_FEISHU_USER.match(cleaned)
    if m:
        return {"platform": "feishu", "target_kind": "dm", "canonical_target_address": cleaned, "recipient_id": m.group(1)}
    m = _A_FEISHU_CHAT.match(cleaned)
    if m:
        return {"platform": "feishu", "target_kind": "group", "canonical_target_address": cleaned, "recipient_id": m.group(1)}
    m = _A_DISCORD_USER.match(cleaned)
    if m:
        return {"platform": "discord", "target_kind": "dm", "canonical_target_address": "discord:@me", "recipient_id": m.group(1)}
    m = _A_DISCORD_CHANNEL.match(cleaned)
    if m:
        return {"platform": "discord", "target_kind": "group", "canonical_target_address": cleaned, "recipient_id": m.group(1)}
    m = _A_WEIXIN_USER.match(cleaned)
    if m:
        return {"platform": "weixin", "target_kind": "dm", "canonical_target_address": "weixin:@me", "recipient_id": m.group(1)}
    return None


def _legacy_claims_parse_dm(target):
    cleaned = str(target or "").strip()
    m = _A_FEISHU_USER.match(cleaned)
    if m:
        return {"platform": "feishu", "target_kind": "dm", "canonical_target_address": cleaned, "recipient_id": m.group(1)}
    m = _A_DISCORD_USER.match(cleaned)
    if m:
        return {"platform": "discord", "target_kind": "dm", "canonical_target_address": "discord:@me", "recipient_id": m.group(1)}
    m = _A_WEIXIN_USER.match(cleaned)
    if m:
        return {"platform": "weixin", "target_kind": "dm", "canonical_target_address": "weixin:@me", "recipient_id": m.group(1)}
    return None


def _legacy_claims_parse_failure_notice(target, *, allow_group=False):
    dm = _legacy_claims_parse_dm(target)
    if dm is not None:
        return dm
    if not allow_group:
        return None
    cleaned = str(target or "").strip()
    m = _C_FEISHU_CHAT.match(cleaned)
    if m:
        return {"platform": "feishu", "target_kind": "group", "canonical_target_address": f"feishu:{m.group(1)}", "recipient_id": m.group(1)}
    m = _A_DISCORD_CHANNEL.match(cleaned)
    if m:
        return {"platform": "discord", "target_kind": "group", "canonical_target_address": f"discord:{m.group(1)}", "recipient_id": m.group(1)}
    return None


def _legacy_receipts_normalize(raw_target):
    cleaned = str(raw_target or "").strip()
    if not cleaned:
        return None
    lowered = cleaned.lower()
    if lowered in ("feishu:@me", "discord:@me", "weixin:@me", "wechat:@me"):
        ch = "weixin" if lowered.startswith("wechat:") else lowered.split(":", 1)[0]
        return ch, f"{ch}:@me"
    if _A_FEISHU_USER.match(cleaned) or _A_FEISHU_CHAT.match(cleaned):
        return "feishu", cleaned
    if _A_DISCORD_USER.match(cleaned) or _A_DISCORD_CHANNEL.match(cleaned):
        return "discord", cleaned
    if _A_WEIXIN_USER.match(cleaned):
        return "weixin", cleaned
    if lowered.startswith("wechat:user:"):
        suffix = cleaned.split(":", 2)[2].strip()
        if suffix and _A_WEIXIN_USER.match(f"weixin:user:{suffix}"):
            return "weixin", f"weixin:user:{suffix}"
    return None


def _legacy_ops_classify(target):
    if not isinstance(target, str) or not target or "\x00" in target or not target.isprintable():
        return None
    if _O_FEISHU_CHAT.fullmatch(target):
        return ("feishu", "group")
    if _O_FEISHU_USER.fullmatch(target):
        return ("feishu", "dm")
    if _O_DISCORD_CHANNEL.fullmatch(target):
        return ("discord", "group")
    if _O_DISCORD_USER.fullmatch(target):
        return ("discord", "dm")
    if _O_WEIXIN_USER.fullmatch(target):
        return ("weixin", "dm")
    return None


def _legacy_ops_chat_binding(platform, chat_address):
    plat = str(platform or "").strip().lower()
    raw = str(chat_address or "").strip()
    if not raw:
        return None
    if plat == "feishu":
        rest = raw[len("feishu:") :] if raw.startswith("feishu:") else raw
        if rest.startswith("chat:"):
            rest = rest[len("chat:") :]
        candidate = f"feishu:chat:{rest}"
        return candidate if _O_FEISHU_CHAT.fullmatch(candidate) else None
    if plat == "discord":
        rest = raw[len("discord:") :] if raw.startswith("discord:") else raw
        rest = rest.split(":thread:", 1)[0]
        if rest.startswith("channel:"):
            rest = rest[len("channel:") :]
        if "/" in rest:
            rest = rest.rsplit("/", 1)[-1]
        candidate = f"discord:channel:{rest}"
        return candidate if _O_DISCORD_CHANNEL.fullmatch(candidate) else None
    return None


CORPUS = sorted({raw for raw, _, _ in ACCEPTED} | {raw for raw in REJECTED if isinstance(raw, str)})

# Inputs a caller refused before and parses now: shorthands, case, the wechat
# alias and spaces around a part, each accepted by some parser before.
_SHORTHAND = {
    "oc_abc",
    "feishu:oc_abc",
    "feishu:ou_abc",
    "discord:123456",
    "FEISHU:USER:ou_abc",
    "feishu:group:oc_abc",
    "feishu:channel:oc_abc",
    "discord:chat:123456",
    "discord:group:123456",
    "discord: 123456",
    "feishu: oc_room",
    "feishu:user: ou_abc",
}
_DM_SHORTHAND = {
    "FEISHU:USER:ou_abc",
    "feishu:ou_abc",
    "feishu:user: ou_abc",
    "wechat:user:wx_bob",
    "WeChat:User:wx_bob",
    "wechat:user: wx_alice",
}
WIDENED = {
    "auto": _SHORTHAND | _DM_SHORTHAND,
    "claims_dm": _DM_SHORTHAND,
    "claims_group": _SHORTHAND | _DM_SHORTHAND,
    "receipts": _SHORTHAND,
    "ops": set(),
}
# Inputs a caller accepted before and refuses now: ids outside the gateway's
# length bounds (it never delivered to them) and Weixin ids with a character
# no platform id carries.
_NON_PRINTABLE = {"weixin:user:bad\x00nul", "weixin:user:bad\x01ctl", "weixin:user:wx\u200b"}
_SHORT_DM = {"discord:user:123", "discord:user:1234", "feishu:user:ou_ab"}
_OUT_OF_BOUNDS_GROUP = {"feishu:chat:oc_a", "feishu:chat:oc_ab", "feishu:chat:oc_" + "a" * 129}
NARROWED = {
    "auto": _NON_PRINTABLE | _SHORT_DM | _OUT_OF_BOUNDS_GROUP,
    "claims_dm": _NON_PRINTABLE | _SHORT_DM,
    "claims_group": _NON_PRINTABLE | _SHORT_DM,
    "receipts": _NON_PRINTABLE | _SHORT_DM | _OUT_OF_BOUNDS_GROUP,
    "ops": set(),
}


def _view(key: str, result: object) -> object:
    """The platform, kind and id a caller's result names."""
    if key == "receipts":
        platform, canonical = result
        parsed = parse_channel_target(canonical)
        return (platform, parsed.kind, parsed.ident)
    if key == "ops":
        return result
    return (result["platform"], result["target_kind"], result["recipient_id"])


def _check(key: str, raw: str, old: object, new: object) -> None:
    if old is not None:
        if raw in NARROWED[key]:
            assert new is None, (key, raw, new)
        else:
            assert raw not in NARROWED[key]
            assert new == old, (key, raw, old, new)
        return
    if raw not in WIDENED[key]:
        assert new is None, (key, raw, new)
        return
    expected = EXPECTED[raw]
    assert new is not None, (key, raw)
    assert _view(key, new) == (expected.platform, expected.kind, expected.ident), (key, raw, new)


@pytest.mark.parametrize("raw", CORPUS)
def test_automation_notifications_parse_target_unchanged(raw: str) -> None:
    _check("auto", raw, _legacy_auto_parse_target(raw), auto_mod._parse_target(raw))


@pytest.mark.parametrize("raw", CORPUS)
def test_failure_notice_claims_parsers_unchanged(raw: str) -> None:
    _check("claims_dm", raw, _legacy_claims_parse_dm(raw), claims_mod._parse_dm_target(raw))
    _check("claims_dm", raw, _legacy_claims_parse_failure_notice(raw), claims_mod._parse_failure_notice_target(raw))
    _check(
        "claims_group",
        raw,
        _legacy_claims_parse_failure_notice(raw, allow_group=True),
        claims_mod._parse_failure_notice_target(raw, allow_group=True),
    )


@pytest.mark.parametrize("raw", CORPUS)
def test_failure_receipts_normalize_unchanged(raw: str) -> None:
    _check("receipts", raw, _legacy_receipts_normalize(raw), receipts_mod.normalize_channel_target(raw))


@pytest.mark.parametrize("raw", CORPUS)
def test_ops_classify_unchanged(raw: str) -> None:
    _check("ops", raw, _legacy_ops_classify(raw), ops_mod.classify_ops_notify_target(raw))


@pytest.mark.parametrize(
    ("platform", "address"),
    [
        ("feishu", "feishu:oc_room_1"),
        ("feishu", "feishu:chat:oc_room_1"),
        ("feishu", "oc_room_1"),
        ("feishu", "feishu:ou_person"),
        ("feishu", "feishu:oc_ab"),
        ("discord", "discord:123456789012345678"),
        ("discord", "discord:channel:123456789012345678"),
        ("discord", "discord:123456789012345678:thread:999"),
        ("discord", "https://discord.com/channels/1/123456789012345678"),
        ("discord", "discord:1234"),
        ("discord", "discord:abc"),
        ("weixin", "weixin:dm:wx"),
        ("feishu", ""),
    ],
)
def test_ops_chat_binding_canonicalization_unchanged(platform: str, address: str) -> None:
    assert ops_mod._canonicalize_chat_binding_target(platform, address) == _legacy_ops_chat_binding(
        platform, address
    )


def test_failure_receipts_is_dm_target() -> None:
    assert receipts_mod._is_dm_target("feishu:user:ou_abc")
    assert receipts_mod._is_dm_target("discord:user:12345")
    assert receipts_mod._is_dm_target("weixin:user:wx_a")
    assert receipts_mod._is_dm_target("weixin:user:@me")
    assert not receipts_mod._is_dm_target("feishu:@me")
    assert not receipts_mod._is_dm_target("feishu:chat:oc_abc")
    assert not receipts_mod._is_dm_target("discord:channel:123456")


# Space after a colon: historical rows written by lenient parsers resolve to the
# same target as before (data-task route dedup, personal Weixin preference).
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("discord: 123456", ("discord", "discord:channel:123456")),
        ("wechat:user: wx_alice", ("weixin", "weixin:user:wx_alice")),
        ("feishu:chat: oc_room", ("feishu", "feishu:chat:oc_room")),
    ],
)
def test_space_after_colon_resolves_to_same_target(raw: str, expected: tuple[str, str]) -> None:
    assert receipts_mod.normalize_channel_target(raw) == expected


def test_weixin_user_at_me_is_an_ordinary_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ops_mod, "is_channel_target_enabled", lambda _target: True)
    assert ops_mod.validate_single_ops_notify_target("weixin:user:@me") == "weixin:user:@me"
    assert ops_mod.parse_ops_notify_targets_json('["weixin:user:@me"]') == ["weixin:user:@me"]
    assert receipts_mod.normalize_channel_target("weixin:user:@me") == ("weixin", "weixin:user:@me")
    assert auto_mod._parse_target("weixin:user:@me")["recipient_id"] == "@me"


def test_ops_validate_normalizes_shorthand(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ops_mod, "is_channel_target_enabled", lambda _target: True)
    assert ops_mod.validate_single_ops_notify_target(" feishu:oc_room ") == "feishu:chat:oc_room"
    assert ops_mod.validate_ops_notify_targets(["discord:123456", "discord:channel:123456"]) == [
        "discord:channel:123456"
    ]
    assert ops_mod.parse_ops_notify_targets_json('["oc_room", "feishu:chat:oc_room", "feishu:@me"]') == [
        "feishu:chat:oc_room"
    ]


# ---------------------------------------------------------------------------
# Saved ops targets are targets the gateway delivers to.
# ---------------------------------------------------------------------------

_GATEWAY_OPS_ALERTS = (
    Path(__file__).resolve().parents[3] / "integrations" / "dalton-channel-gateway" / "src" / "ops-alerts.ts"
)


def _gateway_target_regexes() -> list[re.Pattern[str]]:
    """The target regexes ``isValidOpsAlertTarget`` checks, read from the gateway source."""
    source = _GATEWAY_OPS_ALERTS.read_text(encoding="utf-8")
    found = re.findall(r"const [A-Z_]+_TARGET_RE = /(\^.+\$)/;", source)
    assert len(found) == 5, found
    return [re.compile(pattern) for pattern in found]


def test_ops_save_matches_gateway_and_report_delivery_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ops_mod, "is_channel_target_enabled", lambda _target: True)
    gateway = _gateway_target_regexes()
    saved: list[str] = []
    for raw in CORPUS:
        try:
            saved.append(ops_mod.validate_single_ops_notify_target(raw))
        except ops_mod.DeploymentSettingValidationError:
            continue
    assert len(saved) > 20
    for target in saved:
        assert any(pattern.fullmatch(target) for pattern in gateway), target
        assert reports_mod._target_allowed(target, outcome="failure_text"), target
