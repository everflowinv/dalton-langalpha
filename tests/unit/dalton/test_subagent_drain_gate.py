"""While the backend drains for a deploy, the Task tool starts no subagent.

An ``init`` or ``resume`` is refused before anything is registered, admitted
or queued for a slot, so the drain is not held by new work; ``stop`` and
``update`` still reach running subagents. With no drain, or when the drain
state cannot be read, dispatch runs as before.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec, patch

import pytest

from harness.agent.middleware.background_subagent import task_actions
from harness.agent.middleware.background_subagent.registry import BackgroundTaskRegistry
from src.dalton import subagent_drain_gate
from src.server.database import backend_drain


class _Middleware:
    def __init__(self) -> None:
        self.registry = BackgroundTaskRegistry(thread_id="thread-1")
        self.namespace_owner = None
        self._resume_claims: set[str] = set()
        self.subagent_types = frozenset({"research"})
        self.admitted: list[Any] = []

    async def admit_task_run(self, task: Any, **kwargs: Any) -> str:
        self.admitted.append(task)
        return "run-new"


def _request(action: str) -> Any:
    args = {"action": action, "description": "d", "prompt": "p", "subagent_type": "research"}
    if action != "init":
        args["task_id"] = "k7Xm2p"
    return SimpleNamespace(tool_call={"id": "call-1", "args": args}, runtime=None)


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []

    async def _spawn(mw, task, runner, **kwargs):
        calls.append(task)

    monkeypatch.setattr(task_actions, "spawn_task_writer", _spawn)
    return calls


def _drain(monkeypatch: pytest.MonkeyPatch, draining: bool) -> None:
    monkeypatch.setattr(
        task_actions,
        "backend_draining",
        create_autospec(subagent_drain_gate.backend_draining, return_value=draining),
    )


async def _handler(_request: Any) -> str:
    raise AssertionError("ran in place")


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["init", "resume"])
async def test_a_dispatch_during_a_drain_is_refused_with_nothing_started(
    monkeypatch: pytest.MonkeyPatch, spawned: list[Any], action: str
):
    _drain(monkeypatch, True)
    mw = _Middleware()

    message = await task_actions.handle_task_action(mw, _request(action), _handler)

    assert message.content == subagent_drain_gate.DRAIN_REFUSAL
    assert message.status == "error"
    assert not mw.registry._tasks
    assert mw.admitted == []
    assert spawned == []


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["stop", "update"])
async def test_stop_and_update_still_reach_running_subagents(
    monkeypatch: pytest.MonkeyPatch, action: str
):
    _drain(monkeypatch, True)
    reached: list[str] = []

    async def _handle(*_args: Any, **_kwargs: Any) -> str:
        reached.append(action)
        return action

    monkeypatch.setattr(task_actions, f"_handle_{action}", _handle)
    result = await task_actions.handle_task_action(_Middleware(), _request(action), _handler)

    assert (result, reached) == (action, [action])


@pytest.mark.asyncio
async def test_an_init_with_no_drain_starts_as_before(
    monkeypatch: pytest.MonkeyPatch, spawned: list[Any]
):
    _drain(monkeypatch, False)
    mw = _Middleware()

    message = await task_actions.handle_task_action(mw, _request("init"), _handler)

    assert subagent_drain_gate.DRAIN_REFUSAL not in message.content
    assert "Running in background" in message.content
    assert len(mw.admitted) == 1 and len(spawned) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("draining", "side_effect", "expected"),
    [(True, None, True), (False, None, False), (None, RuntimeError("db down"), False)],
    ids=["draining", "not-draining", "unreadable"],
)
async def test_backend_draining_reads_the_drain_and_fails_open(draining, side_effect, expected):
    fake = create_autospec(
        backend_drain.is_backend_draining, return_value=draining, side_effect=side_effect
    )
    with patch.object(backend_drain, "is_backend_draining", fake):
        assert await subagent_drain_gate.backend_draining() is expected
    fake.assert_awaited_once_with(ignore_closed_pool=True)
