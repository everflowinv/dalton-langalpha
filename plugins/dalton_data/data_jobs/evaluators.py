"""Everflow data-task evaluators.

Core's ``src/dalton/data_jobs/evaluators.py`` loads this file by path when it exists
beside the task manifest and merges ``EVALUATORS`` into its registry. Standalone Core
releases strip ``plugins/dalton_data`` (``scripts/standalone/release_exclusions.py``).
"""

from __future__ import annotations

from src.dalton.data_jobs.evaluators import TaskEvaluationContext, TaskEvaluationResult
from src.dalton.data_jobs.runner_wrapper import extract_last_json_object


def evaluate_t1_t29_bbg_data_pull(
    ctx: TaskEvaluationContext,
) -> TaskEvaluationResult:
    """Evaluator ``bbg_data_pull`` for the Bloomberg data pulls (§3.4.3).

    Checks that the last JSON object in ``stdout`` has ``ok == true`` and ``lines >= 252``.
    """
    payload = extract_last_json_object(ctx.stdout)
    if not isinstance(payload, dict):
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason="bbg_stdout_missing_json_object",
        )
    if payload.get("ok") is not True:
        reason = payload.get("reason") or payload.get("error")
        if reason == "openclaw_not_updated":
            return TaskEvaluationResult(
                ok=False,
                status="failed",
                failure_reason="openclaw_not_updated",
            )
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason=f"bbg_json_ok_false:{reason or payload.get('ok')}",
        )

    lines_val = payload.get("lines")
    if isinstance(lines_val, bool) or not isinstance(lines_val, int) or lines_val < 252:
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason=f"bbg_insufficient_lines:{lines_val}",
        )

    return TaskEvaluationResult(
        ok=True,
        status="succeeded",
        details={
            "lines": lines_val,
            "source": payload.get("source"),
            "path": payload.get("path"),
            "timestamp": payload.get("timestamp"),
        },
    )


EVALUATORS = {"bbg_data_pull": evaluate_t1_t29_bbg_data_pull}
