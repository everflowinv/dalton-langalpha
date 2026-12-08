"""Tests that _lifecycle's outer stop-backup timeout never truncates Dalton's configured backup timeout."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from unittest.mock import create_autospec

import pytest

from src.dalton.services import stop_backup
from src.server.services.computer_manager import _lifecycle
from src.server.services.computer_manager._types import ComputerBinding


def test_outer_stop_backup_deadline_scales_with_dalton_configured_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Dalton configures a backup timeout above 15 minutes, both outer deadlines grow to cover it."""
    monkeypatch.setenv("DALTON_STOP_BACKUP_TOTAL_TIMEOUT_S", "1200")
    monkeypatch.setenv("DALTON_STOP_BACKUP_CLOSE_TIMEOUT_S", "15")

    outer_backup = _lifecycle._effective_stop_backup_deadline_s()
    outer_stop = _lifecycle._effective_stop_deadline_s()

    assert outer_backup >= 1215.0
    assert outer_backup > _lifecycle._STOP_BACKUP_DEADLINE_S
    assert outer_stop >= outer_backup + 600.0
    assert outer_stop > _lifecycle._STOP_DEADLINE_S


def test_outer_stop_backup_deadline_keeps_upstream_floor_for_smaller_dalton_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Dalton's timeout is below 15 minutes, upstream's 15m outer ceiling remains intact."""
    monkeypatch.delenv("DALTON_STOP_BACKUP_TOTAL_TIMEOUT_S", raising=False)
    monkeypatch.delenv("DALTON_STOP_BACKUP_CLOSE_TIMEOUT_S", raising=False)

    assert _lifecycle._effective_stop_backup_deadline_s() == float(
        _lifecycle._STOP_BACKUP_DEADLINE_S
    )
    assert _lifecycle._effective_stop_deadline_s() == float(_lifecycle._STOP_DEADLINE_S)


@pytest.mark.asyncio
async def test_finish_claimed_stop_lets_dalton_stop_backup_handle_its_own_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Dalton's total timeout exceeds the outer ceiling, run_stop_backup handles its own TimeoutError cleanly."""

    binding = ComputerBinding(
        workspace_id="ws-1",
        computer_id="comp-1",
        kind="docker",
        user_id="user-1",
        provider_ref="sbx-1",
        files_backup=True,
    )

    class _Manager(_lifecycle.SessionLifecycleMixin):
        def __init__(self) -> None:
            self.reconciled = False
            self.stopped = False

        def _cached_session(self, computer_id: str):
            return None

        def _session_sandbox_id(self, session):
            return None

        async def _backup_machine_files_to_db(self, computer_id: str, **_kwargs):
            await asyncio.Event().wait()

        async def refresh_computer_disk(self, computer_id: str, *, sandbox_id: str):
            return None

        async def _machine_has_active_tasks(self, computer_id: str, *, workspace_id: str | None = None):
            return False

        async def _retain_machine_stop_claim(self, computer_id: str) -> bool:
            return True

        def _machine_if_known(self, computer_id: str):
            return None

        async def _detached_sandbox_teardown(self, *_args, **_kwargs):
            self.stopped = True
            return True

        async def _settle_machine_stop(self, *_args, **_kwargs):
            return None

        async def _stop_result(self, computer_id: str, workspace_id: str | None):
            return {"status": "stopped"}

        async def _reconcile_provider_stop(self, *_args, **_kwargs):
            self.reconciled = True
            return True

    @asynccontextmanager
    async def _fake_attach(*_args, **_kwargs):
        yield None

    # Simulate an outer ceiling (0.05s) smaller than Dalton's configured total timeout (0.15s).
    monkeypatch.setattr(_lifecycle, "_STOP_BACKUP_DEADLINE_S", 0.05)
    monkeypatch.setattr(_lifecycle, "_DEFAULT_STOP_BACKUP_DEADLINE_S", 0.05)
    monkeypatch.setattr(stop_backup, "_STOP_BACKUP_OUTER_SLACK_S", 0.1)
    monkeypatch.setattr(
        stop_backup,
        "attach_stop_backup_session",
        create_autospec(stop_backup.attach_stop_backup_session, side_effect=_fake_attach),
    )
    monkeypatch.setenv("DALTON_STOP_BACKUP_TOTAL_TIMEOUT_S", "0.15")
    monkeypatch.setenv("DALTON_STOP_BACKUP_CLOSE_TIMEOUT_S", "0.05")
    monkeypatch.setattr(
        _lifecycle, "note_stop_phases", create_autospec(_lifecycle.note_stop_phases, return_value=None)
    )

    manager = _Manager()
    result = await asyncio.wait_for(
        manager._finish_claimed_stop(
            binding, workspace_id="ws-1", durable_sandbox_id="sbx-1"
        ),
        timeout=5.0,
    )

    # Dalton's run_stop_backup handled its own 0.15s timeout and let the stop finish normally
    # instead of raising TimeoutError out of the outer asyncio.timeout at 0.05s.
    assert result["status"] == "stopped"
    assert manager.stopped is True
    assert manager.reconciled is False
