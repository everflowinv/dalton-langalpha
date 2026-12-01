"""Compile-only preflight check for JavaScript workflow scripts.

Blocks only QuickJS syntax / ``meta`` compilation failures (with line numbers
adjusted back from QuickJS's wrapper offset to 1-based script lines). All other
issues (undeclared identifiers, initialization order, return serialization,
subagent types) are left to the runtime.
"""

from __future__ import annotations

import re

from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
    WorkflowMeta,
    WorkflowScriptError,
    acompile_check,
    compile_check,
)


class WorkflowPreflightError(WorkflowScriptError):
    """Raised when a workflow script fails QuickJS syntax or ``meta`` compilation."""


_COMPILE_LOC_RE = re.compile(r"(?:at\s+)?(<input>|eval_script):(\d+)(:\d+)?")


def adjust_compile_error_lines(message: str) -> str:
    """Shift QuickJS wrapper-offset line numbers back to 1-based script lines.

    ``compile_check`` wraps the script in ``(async () => {\\n...\\n})`` (+1 line)
    and compiles via ``new Function(source)`` (+2 lines under ``<input>``), so
    ``<input>:N`` corresponds to script line ``N - 3`` while ``eval_script:N``
    corresponds to ``N - 1``.
    """

    def _shift(match: re.Match[str]) -> str:
        origin = match.group(1)
        raw_line = int(match.group(2))
        col_part = match.group(3) or ""
        offset = 3 if origin == "<input>" else 1
        return f"line {max(1, raw_line - offset)}{col_part}"

    return _COMPILE_LOC_RE.sub(_shift, message)


def check_workflow_script(script: str) -> WorkflowMeta:
    """Run QuickJS syntax / ``meta`` compilation, adjusting wrapper line offsets."""
    try:
        return compile_check(script)
    except WorkflowScriptError as error:
        raise WorkflowPreflightError(adjust_compile_error_lines(str(error))) from error


async def acheck_workflow_script(script: str) -> WorkflowMeta:
    """Run :func:`acompile_check` off the event loop with adjusted line offsets."""
    try:
        return await acompile_check(script)
    except WorkflowScriptError as error:
        raise WorkflowPreflightError(adjust_compile_error_lines(str(error))) from error
