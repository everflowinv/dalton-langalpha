"""Dalton hooks for guarded workspace text writes.

Keeps pinned-parent shell generation and per-request resolved-path write
validation out of upstream sandbox and file-route modules so upstream files
carry only minimal hook calls.
"""

from __future__ import annotations

import posixpath
import shlex
from collections.abc import Callable
from contextvars import ContextVar

PARENT_MOVED_EXIT = 73

resolved_write_check: ContextVar[Callable[[str], None] | None] = ContextVar(
    "dalton_resolved_write_check",
    default=None,
)


def pinned_parent_shell(
    normalized_path: str, exit_code: int = PARENT_MOVED_EXIT
) -> list[str]:
    """Return shell lines that pin cwd to ``normalized_path``'s physical parent dir."""
    expected_parent = shlex.quote(posixpath.dirname(normalized_path))
    rel_target = shlex.quote(f"./{posixpath.basename(normalized_path)}")
    return [
        f'cd -P -- "$(dirname -- "$target")" || exit {exit_code}',
        f'[ "$(pwd -P)" = {expected_parent} ] || exit {exit_code}',
        f"target={rel_target}",
    ]


def run_resolved_write_check(
    client_path: str,
    *,
    normalized: str | None = None,
    work_dir: str | None = None,
) -> None:
    """Invoke the active per-request resolved-path write check, if set.

    When the canonical target resolves to the workspace root itself (no
    filename component under ``work_dir``), passes ``""`` so the active check
    rejects it even on split-computer layouts where ``to_client_path`` folds
    the root directory name as a relative segment.
    """
    check = resolved_write_check.get()
    if check is None:
        return
    if (
        normalized is not None
        and work_dir is not None
        and normalized.rstrip("/") == work_dir.rstrip("/")
    ):
        check("")
        return
    check(client_path)
