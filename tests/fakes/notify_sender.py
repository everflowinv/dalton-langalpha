"""Signature used as the ``create_autospec`` template for injected notify senders."""

from __future__ import annotations

from typing import Any


async def post_notify_spec(
    targets: list[str],
    text: str,
    card: dict[str, Any] | None = None,
    *,
    images: list[dict[str, Any]] | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Shape of a notify sender passed as ``post_notify_fn``; never called directly."""
    raise NotImplementedError
