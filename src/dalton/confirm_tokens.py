"""Reading the ``confirm_token`` a confirmation card's answer carries back.

Kept apart from any one card's module so a tool can check its token without
importing another feature's approval code.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

_ASCII_WHITESPACE = " \t\r\n\v\f"


def _strip_ascii_whitespace(value: str) -> str:
    """Strip only ASCII whitespace so non-ASCII whitespace (e.g. U+00A0) stays visible as a mismatch."""
    return value.strip(_ASCII_WHITESPACE)


def extract_decision_confirm_token(answer: Any) -> str | None:
    """Extract non-empty ``confirm_token`` from ``answer.decisions[0]`` (dict or Pydantic model)."""
    decisions = (
        answer.get("decisions")
        if isinstance(answer, Mapping)
        else getattr(answer, "decisions", None)
    )
    if (
        not isinstance(decisions, Sequence)
        or isinstance(decisions, (str, bytes))
        or not decisions
    ):
        return None
    first = decisions[0]
    raw = (
        first.get("confirm_token")
        if isinstance(first, Mapping)
        else getattr(first, "confirm_token", None)
    )
    if isinstance(raw, str):
        cleaned = _strip_ascii_whitespace(raw)
        if cleaned:
            return cleaned
    return None
