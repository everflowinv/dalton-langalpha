"""Gates every channel send from a chat turn passes before anything leaves."""

from __future__ import annotations

from typing import Any


async def outbound_refusal(config: Any, thread_id: str | None) -> tuple[str, str] | None:
    """``(code, message)`` when this turn may not send outside, else ``None``.

    Two gates: a colleague's chat that has read another member's data
    (``colleague_outbound_guard``), and a thread holding private personal
    calendar data (``personal_integration_guard``).
    """
    # Imported at call time so patches on the guard modules apply.
    from src.dalton.settings import is_dalton_sharing_auth_enabled

    if is_dalton_sharing_auth_enabled():
        from src.dalton.colleague_outbound_guard import (
            OUTBOUND_GUARD_REFUSAL_MESSAGE,
            is_run_outbound_blocked,
        )

        if await is_run_outbound_blocked(config):
            return "colleague_outbound_blocked", OUTBOUND_GUARD_REFUSAL_MESSAGE
    from src.dalton.services.personal_integration_guard import (
        is_thread_personal_private,
    )

    if await is_thread_personal_private(thread_id):
        return (
            "personal_integration_private_only",
            "该对话包含个人日历私密数据，不支持通过自动报告对外投递。",
        )
    return None
