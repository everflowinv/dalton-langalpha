"""Compact terminal workflow run summary persisted to a normally-synced path.

Writes ``.agents/workflow-runs/<thread>/<run_id>.json`` when a workflow run
reaches a terminal state (``completed`` / ``failed`` / ``cancelled``). Keeps
only run metadata, fixed error categories, and per-step metrics — never
prompts, body text, raw exception text, or full child results.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from ptc_agent.core.paths import WorkspaceLayout

WORKFLOW_RUNS_SUMMARY_DIR = f"{WorkspaceLayout.AGENTS_DIR}/workflow-runs"
REVIEWER_SUBAGENT_TYPES: frozenset[str] = frozenset(
    {"dalton-reviewer", "dalton-model-reviewer"}
)
REVIEW_VERDICTS: frozenset[str] = frozenset({"pass", "revise", "block"})
ERROR_CATEGORIES: frozenset[str] = frozenset(
    {
        "timeout",
        "script_error",
        "cancelled",
        "worker_lost",
        "out_of_memory",
        "lock_busy",
        "lock_lost",
        "driver_error",
    }
)


def workflow_run_summary_path(short_thread_id: str, run_id: str) -> str:
    """Return the workspace-relative path for a run's compact terminal summary."""
    return f"{WORKFLOW_RUNS_SUMMARY_DIR}/{short_thread_id}/{run_id}.json"


def format_step_label(label: str | None, *, step_index: int) -> str:
    """Return explicit step label or fall back to ``第 N 步`` (never prompt text)."""
    cleaned = label.strip() if isinstance(label, str) else ""
    return cleaned or f"第 {step_index} 步"


def classify_error(
    status: str,
    error: str | None = None,
    *,
    error_code: str | None = None,
) -> str | None:
    """Map terminal failure/cancellation to a fixed category (never raw error text)."""
    if error_code is not None:
        code = str(error_code).strip().lower()
        if code in ERROR_CATEGORIES:
            return code
    if status == "completed":
        return None
    if status == "cancelled":
        return "cancelled"
    if error:
        lower = str(error).strip().lower()
        if lower in ERROR_CATEGORIES:
            return lower
        if "worker_lost" in lower:
            return "worker_lost"
        if "cancelled" in lower or "canceled" in lower:
            return "cancelled"
        if "cpu_timeout" in lower or "timed out" in lower or "timeout" in lower:
            return "timeout"
        if "out_of_memory" in lower or "out of memory" in lower:
            return "out_of_memory"
        if "script_error" in lower:
            return "script_error"
        return "driver_error"
    if status == "failed":
        return "driver_error"
    return None


def extract_review_metrics(
    parsed: Any,
    *,
    subagent_type: str | None = None,
) -> tuple[str | None, int | None]:
    """Extract reviewer ``(verdict, must_fix_count)`` strictly from reviewer steps."""
    if subagent_type not in REVIEWER_SUBAGENT_TYPES:
        return None, None
    if not isinstance(parsed, dict):
        return None, None
    raw_verdict = parsed.get("verdict")
    cand = raw_verdict.strip().lower() if isinstance(raw_verdict, str) else ""
    verdict = cand if cand in REVIEW_VERDICTS else None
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
    label: str | None,
    status: str,
    duration_s: float,
    retries: int = 0,
    parsed: Any = None,
    subagent_type: str | None = None,
    step_index: int | None = None,
) -> dict[str, Any]:
    """Build one compact step summary dict without prompts, bodies, or full results."""
    resolved_label = (
        format_step_label(label, step_index=step_index)
        if step_index is not None
        else (label.strip() if isinstance(label, str) else "")
    )
    entry: dict[str, Any] = {
        "label": resolved_label,
        "status": str(status),
        "duration_s": round(max(0.0, float(duration_s)), 1),
        "retries": max(0, int(retries)),
    }
    verdict, must_fix_count = extract_review_metrics(
        parsed, subagent_type=subagent_type
    )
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
    error: str | None = None,
    error_code: str | None = None,
    steps: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Build the compact terminal run summary payload."""
    clean_steps: list[dict[str, Any]] = []
    for idx, raw in enumerate(steps, start=1):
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
            "label": format_step_label(raw.get("label"), step_index=idx),
            "status": step_status,
            "duration_s": round(max(0.0, duration_s), 1),
            "retries": max(0, int(raw.get("retries") or 0)),
        }
        raw_subagent_type = raw.get("_subagent_type")
        allow_review = (
            raw_subagent_type is None or raw_subagent_type in REVIEWER_SUBAGENT_TYPES
        )
        if allow_review and step_status != "cancelled":
            raw_verdict = raw.get("verdict")
            if isinstance(raw_verdict, str):
                cand = raw_verdict.strip().lower()
                if cand in REVIEW_VERDICTS:
                    item["verdict"] = cand
            if raw.get("must_fix_count") is not None:
                item["must_fix_count"] = int(raw["must_fix_count"])
        clean_steps.append(item)
    return {
        "run_id": run_id,
        "workflow": workflow_name,
        "status": status,
        "started_at": started_at,
        "ended_at": ended_at,
        "error": classify_error(status, error, error_code=error_code),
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
    error: str | None = None,
    error_code: str | None = None,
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
        error_code=error_code,
        steps=steps,
    )
    await backend.awrite_text(
        rel_path,
        json.dumps(payload, ensure_ascii=False, default=str),
    )
    return rel_path
