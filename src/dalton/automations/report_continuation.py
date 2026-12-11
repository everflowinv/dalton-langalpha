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
_IDENTITY_FIELDS = (
    "user_id",
    "workspace_id",
    "thread_id",
    "run_id",
    "turn_origin_automation_id",
    "automation_execution_id",
)


def read_report_continuation(raw: Any) -> dict[str, str] | None:
    """The three identity fields of a stamp, or None when any one is missing."""
    if not isinstance(raw, Mapping):
        return None
    out = {key: str(raw.get(key) or "").strip() for key in _FIELDS}
    return out if all(out.values()) else None


def extract_automation_turn_identity(config: Any) -> dict[str, str] | None:
    """Return the six server automation-turn fields, or None when any one is missing.

    ``run_id`` may also be carried as ``response_id``. A retry or approval
    resume of an automation turn names the execution it continues
    (``REPORT_CONTINUATION_KEY``) and adds ``continues_run_id``. Nothing is
    read from the database, and caller arguments are not consulted.
    """
    raw_config = config if isinstance(config, Mapping) else {}
    configurable = raw_config.get("configurable")
    cfg = configurable if isinstance(configurable, Mapping) else {}
    continuation = read_report_continuation(cfg.get(REPORT_CONTINUATION_KEY))
    identity: dict[str, str] = {}
    for key in _IDENTITY_FIELDS:
        value = cfg.get(key)
        if key == "run_id" and not str(value or "").strip():
            value = cfg.get("response_id")
        text = str(value or "").strip()
        if not text and continuation is not None:
            if key == "turn_origin_automation_id":
                text = continuation["automation_id"]
            elif key == "automation_execution_id":
                text = continuation["execution_id"]
        if not text:
            return None
        identity[key] = text
    if (
        continuation is not None
        and identity["automation_execution_id"] == continuation["execution_id"]
        and identity["turn_origin_automation_id"] == continuation["automation_id"]
    ):
        identity["continues_run_id"] = continuation["run_id"]
    return identity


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
