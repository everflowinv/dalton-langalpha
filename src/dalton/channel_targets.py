"""One parser for channel target strings (``feishu:user:ou_x``, ``discord:channel:12345``, ...).

Each caller used to carry its own regexes, and they disagreed, so a target one
place saved could be refused where another claimed it. The rules:

- Id lengths match what the channel gateway delivers to (``isValidOpsAlertTarget``
  in ``integrations/dalton-channel-gateway/src/ops-alerts.ts``, and
  ``_target_allowed`` in ``src/dalton/database/automation_reports.py``), so a
  target saved here is never dropped there: Feishu ``ou_`` (person) / ``oc_``
  (group) plus 3-128 of ``[A-Za-z0-9_-]``; Discord 5-32 ASCII digits; Weixin
  1-255 printable characters with no whitespace or colon. Real ids fall inside.
- Platform and kind words are case-insensitive, ``wechat`` names Weixin, and
  spaces around each colon-separated part are dropped (``discord: 123456``), as
  the most lenient parsers did before.
- Shorthands some parser accepted before: ``<platform>:@me``; ``oc_x`` and
  ``feishu:oc_x`` (group); ``feishu:ou_x`` (person); ``discord:<id>`` (channel);
  ``feishu:channel:`` / ``feishu:group:`` / ``discord:chat:`` / ``discord:group:``
  for a group.
- Only ``<platform>:@me`` is the sender's own DM. ``weixin:user:@me`` stays an
  ordinary Weixin id, as before.

Gateway chat addresses such as ``weixin:dm:<id>`` are not notify targets and
stay with the code that reads them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

PLATFORMS: tuple[str, ...] = ("feishu", "discord", "weixin")
SELF = "@me"

_PLATFORM_ALIASES = {"wechat": "weixin"}
_GROUP_WORDS = frozenset({"chat", "channel", "group"})

_FEISHU_USER_ID_RE = re.compile(r"ou_[A-Za-z0-9_-]{3,128}")
_FEISHU_CHAT_ID_RE = re.compile(r"oc_[A-Za-z0-9_-]{3,128}")
_DISCORD_ID_RE = re.compile(r"[0-9]{5,32}")
_WEIXIN_USER_ID_RE = re.compile(r"[^\s:]{1,255}")


@dataclass(frozen=True)
class ChannelTarget:
    """A parsed target: ``kind`` is ``"dm"`` or ``"group"``; ``is_self`` marks ``<platform>:@me``."""

    platform: str
    kind: str
    ident: str
    is_self: bool = False

    @property
    def canonical(self) -> str:
        if self.is_self:
            return f"{self.platform}:{SELF}"
        if self.kind == "dm":
            return f"{self.platform}:user:{self.ident}"
        if self.platform == "feishu":
            return f"feishu:chat:{self.ident}"
        return f"{self.platform}:channel:{self.ident}"


def _dm(platform: str, ident: str) -> ChannelTarget | None:
    if platform == "feishu":
        ok = _FEISHU_USER_ID_RE.fullmatch(ident) is not None
    elif platform == "discord":
        ok = _DISCORD_ID_RE.fullmatch(ident) is not None
    else:
        ok = _WEIXIN_USER_ID_RE.fullmatch(ident) is not None and ident.isprintable()
    return ChannelTarget(platform, "dm", ident) if ok else None


def _group(platform: str, ident: str) -> ChannelTarget | None:
    if platform == "feishu" and _FEISHU_CHAT_ID_RE.fullmatch(ident):
        return ChannelTarget("feishu", "group", ident)
    if platform == "discord" and _DISCORD_ID_RE.fullmatch(ident):
        return ChannelTarget("discord", "group", ident)
    return None


# Canonical target forms, named in error messages.
TARGET_FORMATS: tuple[str, ...] = (
    "feishu:chat:oc_*",
    "feishu:user:ou_*",
    "discord:channel:*",
    "discord:user:*",
    "weixin:user:*",
)

# A target that starts with one of these but does not parse is a malformed id
# of that kind; the error names the kind.
_KIND_PREFIX_LABELS: tuple[tuple[str, str], ...] = (
    ("feishu:oc_", "飞书群"),
    ("feishu:chat:", "飞书群"),
    ("feishu:user:", "飞书私信"),
    ("discord:channel:", "Discord 频道"),
    ("discord:user:", "Discord 私信"),
    ("weixin:user:", "微信私信"),
)

# Platforms that deliver to a person who has not written first. A Weixin DM
# needs a token from the member's last inbound message, so an unprompted
# notice (to an admin, or to a task owner) uses these only.
UNPROMPTED_DM_PLATFORMS: frozenset[str] = frozenset({"feishu", "discord"})


def target_format_error(raw: str) -> str:
    """Why ``raw`` is not a deliverable target, for a string that did not parse (or is ``@me``)."""
    cleaned = str(raw or "").strip()
    for prefix, label in _KIND_PREFIX_LABELS:
        if cleaned.startswith(prefix):
            return f"非法的{label}目标格式: {raw!r}"
    formats = " / ".join(TARGET_FORMATS)
    # Group-shaped ids of channels without groups, and the ``@me`` shorthand.
    if ":chat:" in cleaned or ":channel:" in cleaned or cleaned.endswith(":@me"):
        return f"暂不支持该目标格式 {raw!r}；仅支持 {formats}"
    return f"非法的发送目标格式 {raw!r}；应使用 {formats}"


def is_unprompted_dm(raw: str) -> bool:
    """Whether ``raw`` names a DM (``<platform>:user:``) on a platform in ``UNPROMPTED_DM_PLATFORMS``."""
    return any(raw.startswith(f"{plat}:user:") for plat in UNPROMPTED_DM_PLATFORMS)


# Canonical group prefixes (only Feishu and Discord have groups).
_GROUP_PREFIXES: tuple[str, ...] = ("feishu:chat:", "discord:channel:")


def is_group_target(raw: str) -> bool:
    """Whether ``raw`` is in canonical group form (``feishu:chat:`` / ``discord:channel:``)."""
    return raw.startswith(_GROUP_PREFIXES)


def parse_channel_target(raw: object) -> ChannelTarget | None:
    """Parse a target string, or return ``None`` when it is not a valid target."""
    if not isinstance(raw, str):
        return None
    parts = [part.strip() for part in raw.split(":")]
    if not parts[0]:
        return None
    if len(parts) == 1:
        return _group("feishu", parts[0])
    platform = parts[0].lower()
    platform = _PLATFORM_ALIASES.get(platform, platform)
    if platform not in PLATFORMS:
        return None
    if len(parts) == 2:
        rest = parts[1]
        if rest.lower() == SELF:
            return ChannelTarget(platform, "dm", SELF, is_self=True)
        if platform == "feishu" and rest.startswith("ou_"):
            return _dm("feishu", rest)
        return _group(platform, rest)
    if len(parts) == 3:
        word, ident = parts[1].lower(), parts[2]
        if word == "user":
            return _dm(platform, ident)
        if word in _GROUP_WORDS:
            return _group(platform, ident)
    return None


def normalize_channel_target(raw: object) -> str | None:
    """Return the canonical form of a target string, or ``None`` when it is not valid."""
    parsed = parse_channel_target(raw)
    return parsed.canonical if parsed is not None else None
