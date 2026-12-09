"""The automation execution a retried or resumed turn reports for.

A person's retry of a failed automation turn, or the turn that answers its
approval card, is a public request: it names no execution, and the firing
already settled with the turn it continues. ``automation_report`` still
submits for that execution, so the turn carries the execution's identity
(``REPORT_CONTINUATION_KEY``) in its config and on its run row, where a
later retry of this turn finds it again.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

REPORT_CONTINUATION_KEY = "automation_report_continues"
_FIELDS = ("execution_id", "automation_id", "run_id")


def read_report_continuation(raw: Any) -> dict[str, str] | None:
    """The three identity fields of a stamp, or None when any one is missing."""
    if not isinstance(raw, Mapping):
        return None
    out = {key: str(raw.get(key) or "").strip() for key in _FIELDS}
    return out if all(out.values()) else None


def carried_report_continuation(request: Any, prior: Any) -> dict[str, str] | None:
    """The execution a default retry of a failed automation turn, or an approval
    resume of an interrupted one, reports for; None for any other turn.

    ``run_id`` is the run the execution recorded, which the report check
    compares against the execution row.
    """
    if getattr(request, "retry_of_run_id", None):
        # An explicit checkpoint may belong to another run; only the default
        # retry replays the run whose execution it names.
        if getattr(request, "retry_checkpoint_explicit", False):
            return None
        prev = getattr(prior, "retried", None)
        if not isinstance(prev, Mapping) or prev.get("status") in ("completed", "in_progress"):
            return None
    elif getattr(request, "hitl_response", None):
        prev = getattr(prior, "latest", None)
        if not isinstance(prev, Mapping) or prev.get("status") != "interrupted":
            return None
    else:
        return None
    meta = prev.get("metadata") or {}
    if not isinstance(meta, Mapping):
        return None
    carried = read_report_continuation(meta.get(REPORT_CONTINUATION_KEY))
    if carried is not None:
        return carried
    return read_report_continuation(
        {
            "execution_id": meta.get("automation_execution_id"),
            "automation_id": meta.get("automation_id"),
            "run_id": prev.get("conversation_response_id"),
        }
    )
