"""The ``dalton_discord_history`` headers that ship to the sandbox.

Pure: no database, cache or policy imports, so manifest hashing and tool
generation in the harness can read it while they load. The access policy that
marks an owner's copy lives in ``src.dalton.research_source_access``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

_DISCORD_HISTORY_TOKEN_PLACEHOLDER = "${DALTON_DISCORD_HISTORY_MCP_TOKEN}"

# Set only on the per-owner copy the per-user filter makes for an internal member
# or automation; never shipped to the sandbox. The loaded global config already
# holds the expanded token, so the token itself cannot tell owners apart.
_DISCORD_HISTORY_OWNER_MARKER = "X-Dalton-Discord-History-Owner"


def sandbox_discord_history_headers(
    server: Any,
    headers: Any = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return sandbox HTTP headers for ``dalton_discord_history``.

    - Only applies when ``server.name == "dalton_discord_history"``.
    - The real token ships only on the per-owner copy the per-user filter marks for an
      internal-member or automation owner; it never enters the sandbox ``os.environ``.
    - Otherwise (external member, shared workspace holder, or the unfiltered global config)
      the literal placeholder ``Bearer ${DALTON_DISCORD_HISTORY_MCP_TOKEN}`` so
      the channel gateway rejects the call.
    """
    srv_name = str(getattr(server, "name", "") or "").strip()
    if srv_name != "dalton_discord_history":
        return {}
    raw_headers = getattr(server, "headers", None) if headers is None else headers
    if not raw_headers:
        return {}
    raw = dict(raw_headers)
    authorized = raw.get(_DISCORD_HISTORY_OWNER_MARKER) == "internal"
    shipped: dict[str, str] = {}
    for key, value in raw.items():
        if key == _DISCORD_HISTORY_OWNER_MARKER or str(key).lower() != "authorization":
            continue
        text = str(value or "").strip()
        bearer = text[7:].strip() if text.lower().startswith("bearer ") else text
        if authorized and bearer and bearer != _DISCORD_HISTORY_TOKEN_PLACEHOLDER:
            # The loaded config already holds the expanded token.
            shipped[str(key)] = f"Bearer {bearer}"
        else:
            shipped[str(key)] = f"Bearer {_DISCORD_HISTORY_TOKEN_PLACEHOLDER}"
    return shipped
