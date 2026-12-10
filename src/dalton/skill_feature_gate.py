"""Skill listings gated by the reader's own feature flags.

A turn builds its skill registry with the sender's resolved flags; the
server's listings (the ``/`` menu, the palette, the Plugins page, a skill's
page) read the same flags here, so an opt-in a person has left off hides its
skill everywhere they look.
"""

from __future__ import annotations

from collections.abc import Callable


async def reader_feature_gate(user_id: str) -> Callable[[str], bool]:
    """The user's resolved flags as a skill registry ``feature_resolver``."""
    from src.server.services.features import effective_flags_for_user

    flags = await effective_flags_for_user(user_id)
    return lambda key: flags.get(key, False)


async def skills_off_for_reader(user_id: str) -> frozenset[str]:
    """The platform skills the deployment lists that this reader's flags drop."""
    from harness.agent.middleware.skills import list_skills

    own = {entry["name"] for entry in list_skills(await reader_feature_gate(user_id))}
    return frozenset(entry["name"] for entry in list_skills() if entry["name"] not in own)
