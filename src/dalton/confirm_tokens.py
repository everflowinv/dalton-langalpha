"""Confirmation card tokens: compute, verify, and extract from interrupt answers.

Kept apart from any one card's module so every tool shares one canonical
SHA-256 token computation, constant-time comparison, and answer extraction.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

_ASCII_WHITESPACE = " \t\r\n\v\f"


def _strip_ascii_whitespace(value: str) -> str:
    """Strip only ASCII whitespace so non-ASCII whitespace (e.g. U+00A0) stays visible as a mismatch."""
    return value.strip(_ASCII_WHITESPACE)


def compute_confirm_token(
    scope: str | None,
    fields: Mapping[str, Any],
    *,
    scope_key: str | None = "scope",
    ensure_ascii: bool = False,
    default: Callable[[Any], Any] | None = None,
) -> str:
    """Compute a deterministic SHA-256 hex token over canonical sorted-key JSON.

    When ``scope`` is not ``None`` and ``scope_key`` is non-empty, ``{scope_key: scope}``
    is merged into the serialized mapping. Pass ``scope=None`` (or ``scope_key=None``)
    for payloads whose canonical JSON carries no separate scope field,
    ``ensure_ascii=True`` where legacy callers serialized with ``json.dumps`` defaults,
    and ``default`` (e.g. ``str``) for non-JSON-native field values.
    """
    payload = dict(fields)
    if scope is not None and scope_key:
        payload[scope_key] = scope
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=ensure_ascii,
        default=default,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def verify_confirm_token(returned: str | None, expected: str | None) -> bool:
    """Constant-time comparison of two non-empty confirmation tokens."""
    if not isinstance(returned, str) or not isinstance(expected, str):
        return False
    if not returned or not expected:
        return False
    return hmac.compare_digest(
        returned.encode("utf-8", "surrogatepass"),
        expected.encode("utf-8", "surrogatepass"),
    )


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


__all__ = [
    "compute_confirm_token",
    "extract_decision_confirm_token",
    "verify_confirm_token",
]
