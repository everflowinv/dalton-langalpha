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
