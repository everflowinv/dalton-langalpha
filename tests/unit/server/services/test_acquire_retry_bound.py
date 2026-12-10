"""A3: acquiring a workspace must not recurse through the stop-retry cycle.

Drill finding: with the workspace row at ``running`` and its computer at
``stopped``, the attach's ``stamp_running_computer`` CAS fails
(``_MachineLeftRunning``), acquisition enters ``_await_stop_and_retry``, and
the re-entry lands in a stop wait again — forever. The bound is on the SECOND
stop-wait, counted separately from ``attempt`` (A3 review): a start-failure
retry bumps ``attempt`` without having waited on a stop, and must not turn the
first genuine stop-wait into an error.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import create_autospec

import pytest

from src.server.database.computer import get_computer
from src.server.models.computer import ComputerStatus
from src.server.services.computer_manager import _lifecycle as lifecycle_mod
from src.server.services.computer_manager._lifecycle import SessionLifecycleMixin
from src.server.services.computer_manager._types import ComputerBinding


class _StubSelf(SessionLifecycleMixin):
    """Reaches the (patched) mixin methods; none of the real manager needed."""


_STUB_SELF = _StubSelf()


def _binding() -> ComputerBinding:
    return ComputerBinding(
        workspace_id="ws-1", computer_id="cmp-1", kind="docker", dir_name="ws-1"
    )


def _stopped_computer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        lifecycle_mod,
        "get_computer",
        create_autospec(
            get_computer,
            return_value={"status": ComputerStatus.STOPPED},
        ),
    )


@pytest.mark.asyncio
async def test_second_stop_wait_raises_on_any_computer_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stopped_computer(monkeypatch)
    with pytest.raises(RuntimeError) as exc_info:
        await SessionLifecycleMixin._await_stop_and_retry(
            _STUB_SELF,
            _binding(),
            user_id="u1",
            workspace_user_id="u1",
            on_state_observed=None,
            attempt=1,
            stop_waits=1,
        )
    assert "inconsistent" in str(exc_info.value)
    assert "stopped" in str(exc_info.value)


@pytest.mark.asyncio
async def test_running_workspace_stopped_computer_cycle_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The drill's exact loop: attach fails its CAS, stop-wait retries, the
    re-entry stop-waits again — and the SECOND stop-wait raises instead of
    recursing further."""
    _stopped_computer(monkeypatch)

    stop_waits_seen: list[int] = []

    async def _fake_acquire_session(
        self: Any,
        workspace_id: str,
        *,
        user_id: str | None = None,
        on_state_observed: Any = None,
        _attempt: int = 0,
        _stop_waits: int = 0,
        **_: Any,
    ) -> Any:
        # The workspace row reads 'running' while the machine sits 'stopped':
        # every acquisition re-lands in the stop-wait path.
        stop_waits_seen.append(_stop_waits)
        if _stop_waits > 1:  # pragma: no cover - the fix must prevent this
            raise AssertionError("acquisition recursed past one stop-wait")
        return await SessionLifecycleMixin._await_stop_and_retry(
            self,
            _binding(),
            user_id=user_id,
            workspace_user_id=user_id,
            on_state_observed=on_state_observed,
            attempt=_attempt,
            stop_waits=_stop_waits,
        )

    monkeypatch.setattr(SessionLifecycleMixin, "_acquire_session", _fake_acquire_session)

    with pytest.raises(RuntimeError) as exc_info:
        await SessionLifecycleMixin._await_stop_and_retry(
            _STUB_SELF,
            _binding(),
            user_id="u1",
            workspace_user_id="u1",
            on_state_observed=None,
            attempt=0,
        )
    # Entering at the first stop-wait retries acquisition once (stop_waits=1);
    # that re-entry stop-waits again and the SECOND raises. Bounded, not
    # unbounded.
    assert stop_waits_seen == [1]
    assert "inconsistent" in str(exc_info.value)


@pytest.mark.asyncio
async def test_first_stop_wait_still_waits_and_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first stop-wait behaves as before: settle, then one retry."""
    _stopped_computer(monkeypatch)
    retried: list[tuple[str, int]] = []

    async def _fake_acquire_session(
        self: Any,
        workspace_id: str,
        *,
        user_id: str | None = None,
        on_state_observed: Any = None,
        _attempt: int = 0,
        _stop_waits: int = 0,
        **_: Any,
    ) -> Any:
        retried.append((workspace_id, _stop_waits))
        return "session"

    monkeypatch.setattr(SessionLifecycleMixin, "_acquire_session", _fake_acquire_session)
    result = await SessionLifecycleMixin._await_stop_and_retry(
        _STUB_SELF,
        _binding(),
        user_id="u1",
        workspace_user_id="u1",
        on_state_observed=None,
        attempt=0,
    )
    assert result == "session"
    # The retry carries the incremented stop-wait count.
    assert retried == [("ws-1", 1)]


@pytest.mark.asyncio
async def test_stop_wait_after_a_start_failure_retry_still_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A3 review: `_await_in_flight_start`'s owner-failure retry bumps
    ``attempt`` to 1 with no stop waited. The FIRST genuine stop-wait on that
    chain must still wait and retry — only the second one errors."""
    _stopped_computer(monkeypatch)
    retried: list[int] = []

    async def _fake_acquire_session(
        self: Any,
        workspace_id: str,
        *,
        user_id: str | None = None,
        on_state_observed: Any = None,
        _attempt: int = 0,
        _stop_waits: int = 0,
        **_: Any,
    ) -> Any:
        retried.append(_attempt)
        return "session"

    monkeypatch.setattr(SessionLifecycleMixin, "_acquire_session", _fake_acquire_session)
    result = await SessionLifecycleMixin._await_stop_and_retry(
        _STUB_SELF,
        _binding(),
        user_id="u1",
        workspace_user_id="u1",
        on_state_observed=None,
        attempt=1,  # bumped by the start-failure retry, not by a stop-wait
        stop_waits=0,
    )
    assert result == "session"
    assert retried == [2]


@pytest.mark.asyncio
async def test_in_flight_start_running_reenters_acquire_with_budgets_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Start finishes 'running': the wait re-enters acquisition (upstream #959)
    rather than attaching itself, carrying the attempt and the stop-wait count
    unchanged, so a stop-wait the re-entered acquire meets is still the chain's
    first and the start-retry's attempt does not consume the stop budget."""
    _stopped_computer(monkeypatch)

    async def _fake_wait_start(self: Any, workspace_id: str) -> dict[str, Any]:
        return {"status": "running"}

    retried: list[tuple[int, int]] = []

    async def _fake_acquire_session(
        self: Any,
        workspace_id: str,
        *,
        user_id: str | None = None,
        on_state_observed: Any = None,
        _attempt: int = 0,
        _stop_waits: int = 0,
        **_: Any,
    ) -> Any:
        retried.append((_attempt, _stop_waits))
        return "session"

    monkeypatch.setattr(
        SessionLifecycleMixin, "_wait_for_start_completion", _fake_wait_start
    )
    monkeypatch.setattr(SessionLifecycleMixin, "_acquire_session", _fake_acquire_session)

    result = await SessionLifecycleMixin._await_in_flight_start(
        _STUB_SELF,
        _binding(),
        user_id="u1",
        workspace_user_id="u1",
        on_state_observed=None,
        attempt=1,  # already bumped by the owner-failure retry
        stop_waits=0,
    )
    assert result == "session"
    assert retried == [(1, 0)]


@pytest.mark.asyncio
async def test_joined_start_after_a_stop_wait_keeps_the_stop_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One acquire that already waited out a stop (`_stop_waits=1`) claims a
    start, finds it still 'starting' when it joins (`_JoinedStartStarting`),
    and the start then ends 'stopping': the second stop of the chain reports
    the inconsistency instead of waiting again."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from src.server.services.account import refuse_machine_use
    from src.server.services.computer_manager._attach_only import refuse_start
    from src.server.database.workspace import get_workspace

    monkeypatch.setattr(
        lifecycle_mod,
        "get_computer",
        create_autospec(
            get_computer, return_value={"status": ComputerStatus.STOPPED, "config": {}}
        ),
    )
    monkeypatch.setattr(
        lifecycle_mod, "refuse_machine_use", create_autospec(refuse_machine_use)
    )
    monkeypatch.setattr(lifecycle_mod, "refuse_start", create_autospec(refuse_start))
    monkeypatch.setattr(
        lifecycle_mod,
        "db_get_workspace",
        create_autospec(get_workspace, return_value={"status": ComputerStatus.STOPPED}),
    )
    sleep = create_autospec(lifecycle_mod.asyncio.sleep)
    monkeypatch.setattr(lifecycle_mod.asyncio, "sleep", sleep)

    async def _resolve_binding(workspace_id: str, **_: Any) -> ComputerBinding:
        return _binding()

    @asynccontextmanager
    async def _lock(*_a: Any, **_kw: Any):
        yield

    async def _no_cached(binding: Any, mark: Any) -> None:
        return None

    async def _claim_and_restart(*_a: Any, **_kw: Any) -> Any:
        return SimpleNamespace(sandbox=object())

    async def _joined_starting(*_a: Any, **_kw: Any) -> Any:
        raise lifecycle_mod._JoinedStartStarting("still starting")

    async def _start_ended_stopping(self: Any, workspace_id: str, **_: Any) -> dict[str, Any]:
        return {"status": "stopping"}

    machine = SimpleNamespace(session=None, phase2_event=None)
    for name, fn in {
        "resolve_binding": _resolve_binding,
        "_machine": lambda computer_id: machine,
        "_observed_lock": _lock,
        "_take_valid_cached_session": _no_cached,
        "_claim_and_restart": _claim_and_restart,
        "_complete_phase2_sync": _joined_starting,
    }.items():
        monkeypatch.setattr(_STUB_SELF, name, fn, raising=False)
    monkeypatch.setattr(
        SessionLifecycleMixin, "_wait_for_start_completion", _start_ended_stopping
    )

    with pytest.raises(RuntimeError, match="inconsistent"):
        await SessionLifecycleMixin._acquire_session(
            _STUB_SELF, "ws-1", user_id="u1", _stop_waits=1
        )
    sleep.assert_not_awaited()
