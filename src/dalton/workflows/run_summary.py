"""Compact terminal workflow run summary persisted to a normally-synced path.

Writes ``.agents/workflow-runs/<thread>/<run_id>.json`` when a workflow run
reaches a terminal state (``completed`` / ``failed`` / ``cancelled``). Keeps
only run metadata and per-step metrics — never prompts, body text, or full
child results.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from ptc_agent.core.paths import WorkspaceLayout
from src.server.utils.error_sanitization import sanitize_error_text

WORKFLOW_RUNS_SUMMARY_DIR = f"{WorkspaceLayout.AGENTS_DIR}/workflow-runs"
MAX_ERROR_SUMMARY_CHARS = 500


def workflow_run_summary_path(short_thread_id: str, run_id: str) -> str:
    """Return the workspace-relative path for a run's compact terminal summary."""
    return f"{WORKFLOW_RUNS_SUMMARY_DIR}/{short_thread_id}/{run_id}.json"


def summarize_error(
    error: str | None, *, max_chars: int = MAX_ERROR_SUMMARY_CHARS
) -> str | None:
    """Sanitize and bound a terminal error string to at most ``max_chars`` characters."""
    if not error:
        return None
    cleaned = sanitize_error_text(str(error)).strip()
    if not cleaned:
        return None
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(0, max_chars - 1)] + "…"


def extract_review_metrics(parsed: Any) -> tuple[str | None, int | None]:
    """Extract reviewer ``(verdict, must_fix_count)`` from a parsed child result dict."""
    if not isinstance(parsed, dict):
        return None, None
    raw_verdict = parsed.get("verdict")
    verdict = (
        raw_verdict.strip()
        if isinstance(raw_verdict, str) and raw_verdict.strip()
        else None
    )
    raw_must_fix = parsed.get("must_fix")
    must_fix_count: int | None = None
    if isinstance(raw_must_fix, list):
        must_fix_count = sum(
            1
            for item in raw_must_fix
            if (isinstance(item, str) and item.strip())
            or (not isinstance(item, str) and item is not None)
        )
    if verdict is None and must_fix_count is None:
        return None, None
    return verdict, must_fix_count


def build_step_summary(
    *,
    label: str,
    status: str,
    duration_s: float,
    retries: int = 0,
    parsed: Any = None,
) -> dict[str, Any]:
    """Build one compact step summary dict without prompts, bodies, or full results."""
    entry: dict[str, Any] = {
        "label": str(label),
        "status": str(status),
        "duration_s": round(max(0.0, float(duration_s)), 1),
        "retries": max(0, int(retries)),
    }
    verdict, must_fix_count = extract_review_metrics(parsed)
    if verdict is not None:
        entry["verdict"] = verdict
    if must_fix_count is not None:
        entry["must_fix_count"] = must_fix_count
    return entry


def build_run_summary(
    *,
    run_id: str,
    workflow_name: str,
    status: str,
    started_at: float | None,
    ended_at: float,
    error: str | None,
    steps: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Build the compact terminal run summary payload."""
    clean_steps: list[dict[str, Any]] = []
    for raw in steps:
        step_status = str(raw.get("status") or "unknown")
        if step_status == "running":
            step_status = "cancelled"
            step_started = raw.get("_started_at")
            duration_s = (
                ended_at - float(step_started)
                if isinstance(step_started, (int, float))
                else 0.0
            )
        else:
            duration_s = float(raw.get("duration_s") or 0.0)
        item: dict[str, Any] = {
            "label": str(raw.get("label") or ""),
            "status": step_status,
            "duration_s": round(max(0.0, duration_s), 1),
            "retries": max(0, int(raw.get("retries") or 0)),
        }
        if raw.get("verdict") is not None:
            item["verdict"] = str(raw["verdict"])
        if raw.get("must_fix_count") is not None:
            item["must_fix_count"] = int(raw["must_fix_count"])
        clean_steps.append(item)
    return {
        "run_id": run_id,
        "workflow": workflow_name,
        "status": status,
        "started_at": started_at,
        "ended_at": ended_at,
        "error": summarize_error(error),
        "steps": clean_steps,
    }


async def write_workflow_run_summary(
    backend: Any,
    *,
    short_thread_id: str,
    run_id: str,
    workflow_name: str,
    status: str,
    started_at: float | None,
    ended_at: float,
    error: str | None,
    steps: Sequence[dict[str, Any]],
) -> str:
    """Serialize and write the compact terminal summary to ``.agents/workflow-runs/``."""
    rel_path = workflow_run_summary_path(short_thread_id, run_id)
    payload = build_run_summary(
        run_id=run_id,
        workflow_name=workflow_name,
        status=status,
        started_at=started_at,
        ended_at=ended_at,
        error=error,
        steps=steps,
    )
    await backend.awrite_text(
        rel_path,
        json.dumps(payload, ensure_ascii=False, default=str),
    )
    return rel_path
