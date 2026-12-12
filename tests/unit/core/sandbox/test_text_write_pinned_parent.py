"""Pinned-parent verification for guarded text writes in ``text_write.py``.

Runs the actual shell write script through local bash, matching how the
sandbox executes it, to verify that a guarded write pins its parent directory
via ``cd -P`` + ``pwd -P`` and refuses (``WritePreconditionFailed``) when the
parent path was swapped to a symlink pointing elsewhere.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from unittest.mock import create_autospec

import pytest

from harness.config.core import (
    CoreConfig,
    DaytonaConfig,
    FilesystemConfig,
    LoggingConfig,
    MCPConfig,
    SandboxConfig,
    SecurityConfig,
)
from harness.core.paths import WorkspaceLayout
from harness.core.sandbox import path_resolution, text_write
from harness.core.sandbox.runtime import ExecResult
from harness.core.sandbox.sandbox import Sandbox
from harness.core.sandbox.text_write import (
    WriteGuard,
    WritePreconditionFailed,
    awrite_file_text,
    awrite_file_text_guarded,
)
from tests.unit.sandbox_call_fakes import FakeSandboxCalls


class _LocalRuntime:
    """Runs write scripts with local bash and supports staged uploads."""

    def __init__(
        self,
        root: Path,
        before_exec: Callable[[str], None] | None = None,
    ) -> None:
        self.root = root
        self._before_exec = before_exec

    async def exec(self, command: str, timeout: int = 60) -> ExecResult:
        if self._before_exec is not None:
            self._before_exec(command)
        done = subprocess.run(
            ["/bin/bash", "-c", command],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=self.root,
            timeout=timeout,
        )
        return ExecResult(
            stdout=done.stdout,
            stderr=done.stderr,
            exit_code=done.returncode,
        )

    async def upload_file(self, content: bytes, path: str) -> None:
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)


def _sandbox(runtime: _LocalRuntime, root: Path) -> Sandbox:
    sandbox = create_autospec(Sandbox, instance=True)
    sandbox.sandbox_id = "sb-local-pinned"
    sandbox._work_dir = str(root)
    sandbox.config = CoreConfig(
        sandbox=SandboxConfig(daytona=DaytonaConfig(api_key="test-key")),
        security=SecurityConfig(),
        mcp=MCPConfig(),
        logging=LoggingConfig(),
        filesystem=FilesystemConfig(
            working_directory=str(root),
            allowed_directories=[str(root)],
            enable_path_validation=True,
        ),
    )
    sandbox.workspace.return_value = WorkspaceLayout(str(root))
    sandbox.normalize_path.side_effect = (
        lambda path, project=None: path_resolution.normalize_path(sandbox, path, project)
    )
    sandbox.validate_path.side_effect = (
        lambda path, project=None: path_resolution.validate_path(sandbox, path, project)
    )
    sandbox.runtime = runtime
    sandbox._wait_ready.return_value = None

    async def _call(fn, *args, retry_policy=None, **kwargs):
        return await fn(*args, **kwargs)

    sandbox._runtime_call.side_effect = _call
    sandbox._exec_call.side_effect = FakeSandboxCalls._exec_call.__get__(sandbox)
    sandbox._upload_call.side_effect = FakeSandboxCalls._upload_call.__get__(sandbox)
    return sandbox


@pytest.mark.asyncio
async def test_guarded_write_succeeds_in_expected_parent(tmp_path: Path) -> None:
    root = Path(os.path.realpath(tmp_path)) / "ws"
    notes_dir = root / "notes"
    notes_dir.mkdir(parents=True)
    target = notes_dir / "thesis.md"

    sandbox = _sandbox(_LocalRuntime(root), root)
    stamp = await awrite_file_text_guarded(
        sandbox, str(target), "hello pinned parent\n", WriteGuard()
    )

    assert stamp
    assert target.read_text(encoding="utf-8") == "hello pinned parent\n"
    assert [p.name for p in notes_dir.iterdir()] == ["thesis.md"]


@pytest.mark.asyncio
async def test_guarded_write_handles_spaces_and_single_quotes_in_filename(
    tmp_path: Path,
) -> None:
    root = Path(os.path.realpath(tmp_path)) / "ws"
    notes_dir = root / "Q3 '26 notes"
    notes_dir.mkdir(parents=True)
    filename = "Bob's Q3 '26 thesis draft.md"
    target = notes_dir / filename

    sandbox = _sandbox(_LocalRuntime(root), root)
    stamp = await awrite_file_text_guarded(
        sandbox, str(target), "quoted & spaced content\n", WriteGuard()
    )

    assert stamp
    assert target.read_text(encoding="utf-8") == "quoted & spaced content\n"
    assert [p.name for p in notes_dir.iterdir()] == [filename]


@pytest.mark.asyncio
async def test_guarded_write_rejects_swapped_parent_symlink(tmp_path: Path) -> None:
    base = Path(os.path.realpath(tmp_path))
    root = base / "ws"
    outside = base / "outside"
    notes_dir = root / "notes"
    notes_dir.mkdir(parents=True)
    outside.mkdir(parents=True)

    swapped = False

    def _swap_parent_before_script(_command: str) -> None:
        nonlocal swapped
        if not swapped:
            swapped = True
            notes_dir.rmdir()
            notes_dir.symlink_to(outside)

    sandbox = _sandbox(_LocalRuntime(root, before_exec=_swap_parent_before_script), root)
    target = notes_dir / "escape.md"

    with pytest.raises(WritePreconditionFailed):
        await awrite_file_text_guarded(
            sandbox, str(target), "should not escape", WriteGuard()
        )

    assert swapped is True
    assert list(outside.iterdir()) == []


@pytest.mark.asyncio
async def test_guarded_staged_write_rejects_swapped_parent_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(text_write, "_INLINE_TEXT_WRITE_LIMIT", 8)
    base = Path(os.path.realpath(tmp_path))
    root = base / "ws"
    outside = base / "outside"
    root.mkdir(parents=True)
    outside.mkdir(parents=True)

    notes_link = root / "notes"
    notes_link.symlink_to(outside)

    sandbox = _sandbox(_LocalRuntime(root), root)
    target = notes_link / "large-escape.md"

    with pytest.raises(WritePreconditionFailed):
        await awrite_file_text_guarded(
            sandbox, str(target), "large payload beyond inline cap", WriteGuard()
        )

    # Neither the target nor the staged temp file remains in the symlink target.
    assert list(outside.iterdir()) == []


@pytest.mark.asyncio
async def test_unguarded_write_keeps_existing_behavior_with_symlink_parent(
    tmp_path: Path,
) -> None:
    base = Path(os.path.realpath(tmp_path))
    root = base / "ws"
    real_notes = base / "real_notes"
    root.mkdir(parents=True)
    real_notes.mkdir(parents=True)

    notes_link = root / "notes"
    notes_link.symlink_to(real_notes)

    sandbox = _sandbox(_LocalRuntime(root), root)
    target = notes_link / "agent.md"

    written = await awrite_file_text(sandbox, str(target), "agent unguarded write")

    assert written is True
    assert (real_notes / "agent.md").read_text(encoding="utf-8") == "agent unguarded write"
