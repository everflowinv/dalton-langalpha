"""Workflow driver journal + resume: every dispatch is journaled before and
after, and a resumed run replays a recorded dispatch only while its declared
artifacts still hash the same.

The fakes mirror ``tests/unit/middleware/workflow`` — a recording registry, a
scripted dispatcher, a dict-backed filesystem — so the driver under test is
the real one.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass, field
from fnmatch import fnmatch
from inspect import isawaitable
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest
from deepagents.backends.protocol import ExecuteResponse
from langchain_core.messages import ToolMessage
from langgraph.types import Command

from ptc_agent.agent.backends.sandbox import SandboxBackend
from ptc_agent.agent.middleware.background_subagent.registry import (
    BackgroundTaskRegistry,
)
from ptc_agent.agent.middleware.background_subagent.workflow.driver import (
    WorkflowDriver,
    WorkflowRunSpec,
)
from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
    compile_check,
)
from src.config.models import WorkflowOrchestrationConfig
from src.dalton.workflows.journal import WorkflowJournal, engine_safe
from tests.unit.middleware.workflow.conftest import FakeBackend, workflow_script


def make_fs_backend(files: dict[str, str] | None = None) -> Any:
    """A spec'd ``SandboxBackend`` serving a dict filesystem whose writes
    read back (the journal's append is read-modify-write) and whose glob
    walks the same store — the two behaviors the journal needs. An absent
    path answers ``FileNotFoundError``, the one read result that says
    missing outright, so the artifact probe's read fallback can see it."""
    backend = create_autospec(SandboxBackend, instance=True)
    store = dict(files or {})

    async def _aread_text(path: str) -> str | None:
        if path not in store:
            raise FileNotFoundError(path)
        return store[path]

    async def _awrite_text(path: str, content: str) -> bool:
        store[path] = content
        return True

    async def _aglob_paths(pattern: str, path: str = ".") -> list[str]:
        return [key for key in store if fnmatch(key, pattern)]

    backend.aread_text.side_effect = _aread_text
    backend.awrite_text.side_effect = _awrite_text
    backend.aglob_paths.side_effect = _aglob_paths
    backend.files = store
    backend.writes = store  # writes ARE the store, so tests read them back
    return backend


def _caps(**overrides: Any) -> WorkflowOrchestrationConfig:
    """The real config object — keys are checked, so a renamed field fails
    the suite instead of becoming an unread attribute."""
    values = WorkflowOrchestrationConfig().model_dump()
    unknown = overrides.keys() - values.keys()
    assert not unknown, f"not WorkflowOrchestrationConfig fields: {sorted(unknown)}"
    values.update(overrides)
    return WorkflowOrchestrationConfig(**values)


@dataclass
class Immediate:
    result: Any
    usage: list[dict[str, Any]] | None = None


def _as_writer_result(result: Any) -> Any:
    inner = result.get("result") if isinstance(result, dict) else None
    if not isinstance(inner, str):
        return result
    message = ToolMessage(content=inner, tool_call_id="child")
    return {**result, "result": Command(update={"messages": [message]})}


class RecordingRegistry(BackgroundTaskRegistry):
    def __init__(self) -> None:
        super().__init__(thread_id="thread-1")
        self.events: list[dict[str, Any]] = []

    async def _spill_records_to_redis(
        self, task: Any, records: list[dict[str, Any]]
    ) -> None:
        self.events.extend(record["data"] for record in records)


@dataclass
class Fail:
    """A child whose writer raises — the dispatch-level failure arm."""

    error: str


def make_dispatcher(
    registry: RecordingRegistry,
    behaviors: list[Immediate | Fail | None] | None = None,
) -> Any:
    """A spec'd ``SubagentDispatcher`` (create_autospec) with the scripted
    child behaviors installed as ``dispatch``'s side effect — the spec keeps
    the call surface honest, the fake keeps the runs hermetic."""
    from ptc_agent.agent.middleware.background_subagent.dispatch import (
        SubagentDispatcher,
    )
    from ptc_agent.agent.middleware.background_subagent.middleware import (
        BackgroundSubagentMiddleware,
    )

    dispatcher = create_autospec(SubagentDispatcher, instance=True)
    middleware = create_autospec(BackgroundSubagentMiddleware, instance=True)
    middleware.registry = registry
    dispatcher.middleware = middleware
    # The real class derives `registry` off middleware; wire it explicitly on
    # the autospec instance, whose property is a plain attribute.
    dispatcher.registry = registry
    dispatcher.subagent_types = ["general-purpose", "dalton-evidence"]
    calls: list[dict[str, Any]] = []
    behaviors = list(behaviors or [])
    registry_ref = registry

    async def _dispatch(**kwargs: Any) -> Any:
        index = len(calls)
        calls.append(kwargs)
        behavior = behaviors[index] if index < len(behaviors) else None
        if behavior is None:
            behavior = Immediate({"success": True, "result": "ok"})
        task = await registry_ref.register(
            tool_call_id=f"child-{index}",
            description=kwargs["description"],
            prompt=kwargs["prompt"],
            subagent_type=kwargs["subagent_type"],
            run_id=kwargs["run_id"],
            owner_task_id=kwargs["owner_task_id"],
        )
        if isinstance(behavior, Fail):
            task.per_call_records = []

            async def _raise() -> Any:
                raise RuntimeError(behavior.error)

            task.asyncio_task = asyncio.create_task(_raise())
            return task
        task.per_call_records = list(behavior.usage or [])

        async def _finish() -> Any:
            return _as_writer_result(behavior.result)

        task.asyncio_task = asyncio.create_task(_finish())
        return task

    dispatcher.dispatch.side_effect = _dispatch
    dispatcher.calls = calls
    return dispatcher


def _script(body: str) -> str:
    return workflow_script(body, name="journal-test", description="journal test")


async def _make_driver(
    backend: FakeBackend | None = None,
    *,
    behaviors: list[Immediate | None] | None = None,
    journal_source: str | None = None,
    progress_path: str | None = None,
) -> tuple[WorkflowDriver, Any, FakeBackend]:
    registry = RecordingRegistry()
    run_task = await registry.register(
        tool_call_id="workflow-run",
        description="journal test",
        prompt="script",
        subagent_type="workflow",
        run_id="launch-1",
    )
    dispatcher = make_dispatcher(registry, behaviors)
    backend = backend or make_fs_backend()
    spec = WorkflowRunSpec(
        run_task=run_task,
        registry=registry,
        dispatcher=dispatcher,
        backend=backend,
        thread_id="thread-1",
        short_thread_id="short-1",
        script=_script("return 1;"),
        meta=compile_check(_script("return 1;")),
        source="inline",
        caps=_caps(),
        journal_source=journal_source,
        progress_path=progress_path,
    )
    driver = WorkflowDriver(spec)
    # The dispatch gate the driver builds in run(); journal tests drive
    # agent() directly, so hand it the semaphore here.
    driver._sem = asyncio.Semaphore(4)
    return driver, dispatcher, backend


def _journal_entry(
    *,
    label: str,
    prompt: str,
    result: Any = None,
    status: str = "ok",
    artifacts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "label": label,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "status": status,
        "result": result,
        "result_kind": "parsed",
        "artifacts": artifacts or [],
        "replayable": True,
    }


@pytest.mark.asyncio
async def test_workflow_journal_records_pending_then_outcome() -> None:
    """A dispatch writes its intent before the child runs and its outcome —
    with declared artifact digests — after. Extraction is the real
    ``extract_result_content`` (the Command/ToolMessage shape the writer
    produces is exactly what it unwraps)."""
    payload = {"files": ["research/note.md"], "summary": "written"}
    driver, _, backend = await _make_driver(
        make_fs_backend({"research/note.md": "证据" * 100}),
        behaviors=[Immediate({"success": True, "result": json.dumps(payload)})],
    )
    # A schema makes the parsed dict (with `files`) what gets recorded.
    schema = {
        "type": "object",
        "properties": {"files": {"type": "array", "items": {"type": "string"}}},
        "required": ["files"],
    }

    value = await driver.agent("do the work", {"label": "支线", "schema": schema})

    assert value == payload
    journal = json.loads(
        backend.writes[".agents/threads/short-1/workflows/" + driver.wf_task_id + "/journal/支线.json"]
    )
    assert journal["label"] == "支线"
    statuses = [entry["status"] for entry in journal["dispatches"]]
    assert statuses[0] == "pending" and statuses[-1] == "ok"
    outcome = journal["dispatches"][-1]
    assert outcome["result"] == payload
    assert outcome["artifacts"] == [
        {
            "path": "research/note.md",
            "sha256": hashlib.sha256(("证据" * 100).encode("utf-8")).hexdigest(),
        }
    ]


@pytest.mark.asyncio
async def test_workflow_resume_replay_skips_the_dispatch() -> None:
    """A matching journal entry (label + prompt hash + artifact hashes) is
    returned without touching the dispatcher."""
    prompt = "do the work again"
    old_run = "task-old-1"
    backend = make_fs_backend(
        {
            "research/note.md": "证据" * 100,
            f".agents/threads/short-1/workflows/{old_run}/journal/支线.json": json.dumps(
                {
                    "label": "支线",
                    "dispatches": [
                        _journal_entry(
                            label="支线",
                            prompt=prompt,
                            result={"files": ["research/note.md"], "summary": "recorded"},
                            artifacts=[
                                {
                                    "path": "research/note.md",
                                    "sha256": hashlib.sha256(
                                        ("证据" * 100).encode("utf-8")
                                    ).hexdigest(),
                                }
                            ],
                        )
                    ],
                },
                ensure_ascii=False,
            ),
        }
    )
    driver, dispatcher, _ = await _make_driver(
        backend, journal_source=f".agents/threads/short-1/workflows/{old_run}"
    )

    value = await driver.agent(prompt, {"label": "支线"})
    assert value == {"files": ["research/note.md"], "summary": "recorded"}
    assert dispatcher.calls == [], "a replayed dispatch must not reach children"

    # The replay is journaled into the new run, marked with its origin.
    journal = json.loads(
        backend.writes[f".agents/threads/short-1/workflows/{driver.wf_task_id}/journal/支线.json"]
    )
    replay = journal["dispatches"][-1]
    assert replay["status"] == "ok"
    assert replay["resumed_from"] == f".agents/threads/short-1/workflows/{old_run}"


@pytest.mark.asyncio
async def test_workflow_resume_replay_rejects_changed_artifacts() -> None:
    """A file rewritten since the record forces the dispatch again."""
    prompt = "do the work again"
    old_run = "task-old-2"
    stale_digest = hashlib.sha256(b"stale").hexdigest()
    backend = make_fs_backend(
        {
            "research/note.md": "new content that no longer matches",
            f".agents/threads/short-1/workflows/{old_run}/journal/支线.json": json.dumps(
                {
                    "label": "支线",
                    "dispatches": [
                        _journal_entry(
                            label="支线",
                            prompt=prompt,
                            result={"files": ["research/note.md"]},
                            artifacts=[{"path": "research/note.md", "sha256": stale_digest}],
                        )
                    ],
                },
                ensure_ascii=False,
            ),
        }
    )
    driver, dispatcher, _ = await _make_driver(
        backend,
        behaviors=[Immediate({"success": True, "result": "fresh dispatch"})],
        journal_source=f".agents/threads/short-1/workflows/{old_run}",
    )

    value = await driver.agent(prompt, {"label": "支线"})
    assert value == "fresh dispatch"
    assert len(dispatcher.calls) == 1, "a changed artifact must re-dispatch"


@pytest.mark.asyncio
async def test_workflow_resume_replay_ignores_non_ok_entries() -> None:
    """A pending or failed record is never replayed as work."""
    prompt = "never finished"
    old_run = "task-old-3"
    backend = make_fs_backend(
        {
            f".agents/threads/short-1/workflows/{old_run}/journal/支线.json": json.dumps(
                {
                    "label": "支线",
                    "dispatches": [
                        _journal_entry(label="支线", prompt=prompt, status="pending"),
                        _journal_entry(label="支线", prompt=prompt, status="error"),
                    ],
                },
                ensure_ascii=False,
            ),
        }
    )
    driver, dispatcher, _ = await _make_driver(
        backend,
        behaviors=[Immediate({"success": True, "result": "ran for real"})],
        journal_source=f".agents/threads/short-1/workflows/{old_run}",
    )

    value = await driver.agent(prompt, {"label": "支线"})
    assert value == "ran for real"
    assert len(dispatcher.calls) == 1


# ------------------------------------------------- empty-artifact ok answers
# A child whose schema-valid ok answer declares a files/file field but parses
# to no path (the timed-out valuation branch's `{files: [], summary: "未落盘"}`)
# reported writing nothing: the record is never replayable, at write time or
# against a legacy journal, so the branch re-dispatches after the gap is
# filled on disk.

_SCHEMA_FILES = {
    "type": "object",
    "properties": {
        "files": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
    "required": ["files"],
}


@pytest.mark.asyncio
async def test_ok_result_with_empty_files_is_never_replayable() -> None:
    """The journal record for an empty-files ok answer is partial — the child
    reported writing nothing (R3a #5: the branch whose Write the time limit
    refused), so the script gets null and a resume must run the dispatch
    again rather than resurrect the emptiness."""
    empty = {"files": [], "summary": "未落盘，本轮超时"}
    driver, _, backend = await _make_driver(
        make_fs_backend(),
        behaviors=[Immediate({"success": True, "result": json.dumps(empty)})],
    )

    value = await driver.agent("fetch it", {"label": "支线", "schema": _SCHEMA_FILES})

    assert value is None
    journal = json.loads(
        backend.writes[f".agents/threads/short-1/workflows/{driver.wf_task_id}/journal/支线.json"]
    )
    outcome = journal["dispatches"][-1]
    assert outcome["status"] == "partial"
    assert outcome["replayable"] is False
    assert outcome["artifacts"] == []
    assert outcome["missing_artifacts"]


@pytest.mark.asyncio
async def test_legacy_empty_files_entry_re_dispatches_on_resume() -> None:
    """A journal written before the guard (``replayable: true``, no
    artifacts) is still not replayed: the empty claim is judged at read
    time too."""
    prompt = "fetch it again"
    old_run = "task-old-4"
    backend = make_fs_backend(
        {
            f".agents/threads/short-1/workflows/{old_run}/journal/支线.json": json.dumps(
                {
                    "label": "支线",
                    "dispatches": [
                        _journal_entry(
                            label="支线",
                            prompt=prompt,
                            result={"files": [], "summary": "未落盘"},
                            artifacts=[],
                        )
                    ],
                },
                ensure_ascii=False,
            ),
        }
    )
    driver, dispatcher, _ = await _make_driver(
        backend,
        behaviors=[Immediate({"success": True, "result": "ran again"})],
        journal_source=f".agents/threads/short-1/workflows/{old_run}",
    )

    value = await driver.agent(prompt, {"label": "支线"})
    assert value == "ran again"
    assert len(dispatcher.calls) == 1, "an empty-files ok record must re-dispatch"


@pytest.mark.asyncio
async def test_block_fill_resume_chain_reads_the_new_content() -> None:
    """The complete round-2 repair chain, through the real driver, journal
    and ``extract_result_content`` (no substitution):

    1. run 1's branch answers ok with NO files — journaled non-replayable,
       the record a workflow block leaves behind;
    2. the main thread fills the file; a resume re-dispatches the branch and
       the fresh answer pins the NEW content's digest;
    3. later steps read that new content — the bytes on disk, the journal's
       pinned digest and the replayed answer all agree, and content changed
       after the pin refuses the replay.
    """
    prompt = "write the valuation branch"
    schema = _SCHEMA_FILES
    path = "research/valuation.md"
    new_content = "主线程补齐后的估值稿：ln(P1/P0) 分解与可比表 v2"
    filled = {"files": [path], "summary": "written"}

    # Step 1: ok with empty files — a partial record (R3a #5), the block-
    # shaped answer a workflow leaves behind.
    empty = {"files": [], "summary": "未落盘"}
    driver1, dispatcher1, backend1 = await _make_driver(
        make_fs_backend({"research/valuation.md": "占位"}),
        behaviors=[Immediate({"success": True, "result": json.dumps(empty)})],
    )
    value1 = await driver1.agent(prompt, {"label": "估值历史与可比", "schema": schema})
    assert value1 is None
    assert len(dispatcher1.calls) == 1
    journal1_path = (
        f".agents/threads/short-1/workflows/{driver1.wf_task_id}/journal/估值历史与可比.json"
    )
    assert json.loads(backend1.writes[journal1_path])["dispatches"][-1]["replayable"] is False

    # Step 2: the gap is filled; resume re-dispatches and pins the NEW content.
    source1 = f".agents/threads/short-1/workflows/{driver1.wf_task_id}"
    driver2, dispatcher2, backend2 = await _make_driver(
        make_fs_backend(
            {
                path: new_content,
                f"{source1}/journal/估值历史与可比.json": backend1.writes[journal1_path],
            }
        ),
        behaviors=[Immediate({"success": True, "result": json.dumps(filled)})],
        journal_source=source1,
    )
    value2 = await driver2.agent(prompt, {"label": "估值历史与可比", "schema": schema})
    assert value2["files"] == [path]
    assert len(dispatcher2.calls) == 1, "the empty record must not have replayed"
    journal2_path = (
        f".agents/threads/short-1/workflows/{driver2.wf_task_id}/journal/估值历史与可比.json"
    )
    outcome2 = json.loads(backend2.writes[journal2_path])["dispatches"][-1]
    assert outcome2["artifacts"] == [
        {"path": path, "sha256": hashlib.sha256(new_content.encode("utf-8")).hexdigest()}
    ], "the pin is the digest of the NEW content, not just its path"

    # Step 3: later steps read the new content — disk, digest and replay agree.
    assert await backend2.aread_text(path) == new_content
    source2 = f".agents/threads/short-1/workflows/{driver2.wf_task_id}"
    driver3, dispatcher3, backend3 = await _make_driver(
        make_fs_backend(
            {
                path: new_content,
                f"{source2}/journal/估值历史与可比.json": backend2.writes[journal2_path],
            }
        ),
        journal_source=source2,
    )
    value3 = await driver3.agent(prompt, {"label": "估值历史与可比", "schema": schema})
    assert dispatcher3.calls == [], "the pinned, unchanged content replays"
    assert value3 == engine_safe(filled)

    # And the content binding cuts both ways: changed after the pin, the
    # replay is refused and the dispatch runs again.
    mutated = new_content + "\n事后改动"
    driver4, dispatcher4, _ = await _make_driver(
        make_fs_backend(
            {
                path: mutated,
                f"{source2}/journal/估值历史与可比.json": backend2.writes[journal2_path],
            }
        ),
        behaviors=[Immediate({"success": True, "result": json.dumps(filled)})],
        journal_source=source2,
    )
    value4 = await driver4.agent(prompt, {"label": "估值历史与可比", "schema": schema})
    assert len(dispatcher4.calls) == 1, "changed content must re-dispatch"
    assert value4["files"] == [path]


@pytest.mark.asyncio
async def test_workflow_progress_file_tracks_the_run() -> None:
    driver, _, backend = await _make_driver(
        FakeBackend(), progress_path="research/2026-10-23-ic/.progress.json"
    )

    driver.phase("取证")
    await driver._journal.write_progress("running")

    progress = json.loads(backend.writes["research/2026-10-23-ic/.progress.json"])
    assert progress["workflow"] == "journal-test"
    assert progress["run_id"] == driver.wf_task_id
    assert progress["phases"] == ["取证"]
    assert progress["status"] == "running"


def test_workflow_engine_safe_replaces_only_empty_strings() -> None:
    assert engine_safe({"a": "", "b": "x", "c": [0, False, None, "", " "]}) == {
        "a": None,
        "b": "x",
        "c": [0, False, None, None, " "],
    }
    assert engine_safe("") is None
    assert engine_safe("done") == "done"


# --------------------------------------------------------------- tool resume
# The launch-side of resume: the old run must be terminal everywhere the
# ledger can see, and its script snapshot must match what is about to run.


def make_ledger(open_rows: list[dict[str, Any]]) -> Any:
    """A spec'd ``SubagentRunCoordinator`` answering the one query resume
    admission reads (``list_open_workflow_runs``) with real-shaped rows."""
    from src.server.services.subagent_run_coordinator import (
        SubagentRunCoordinator,
    )

    ledger = create_autospec(SubagentRunCoordinator, instance=True)

    async def _rows() -> list[dict[str, Any]]:
        return open_rows

    ledger.list_open_workflow_runs.side_effect = _rows
    return ledger


def make_tool_middleware() -> Any:
    """A spec'd ``BackgroundSubagentMiddleware`` — a ledgered deployment
    always has a checkpointer, which the launch path demands before any
    resume logic runs."""
    from ptc_agent.agent.middleware.background_subagent.middleware import (
        BackgroundSubagentMiddleware,
    )

    middleware = create_autospec(BackgroundSubagentMiddleware, instance=True)
    middleware.registry = RecordingRegistry()
    middleware.checkpointer = object()

    async def _admit_task_run(task: Any, **kwargs: Any) -> str:
        return ""

    middleware.admit_task_run.side_effect = _admit_task_run
    return middleware


def make_tool_dispatcher() -> Any:
    """A spec'd ``SubagentDispatcher`` over the spec'd middleware."""
    from ptc_agent.agent.middleware.background_subagent.dispatch import (
        SubagentDispatcher,
    )

    dispatcher = create_autospec(SubagentDispatcher, instance=True)
    middleware = make_tool_middleware()
    dispatcher.middleware = middleware
    # The real class derives `registry` from middleware; an autospec instance
    # exposes the property as a plain attribute, so wire it explicitly.
    dispatcher.registry = middleware.registry
    dispatcher.subagent_types = ["general-purpose"]
    return dispatcher


class CapturingDriver:
    """Records the spec the launch built and hands back a spec'd driver —
    the launch path only constructs and spawns it, never runs it here."""

    specs: list[Any] = []

    @classmethod
    def capture(cls, spec: Any) -> Any:
        cls.specs.append(spec)
        return create_autospec(WorkflowDriver, instance=True)


def make_prebuilt(workflows: dict[str, str]) -> Any:
    """A spec'd ``PrebuiltWorkflowRegistry`` answering from a dict."""
    from ptc_agent.agent.middleware.background_subagent.workflow.prebuilt import (
        PrebuiltWorkflowRegistry,
    )

    registry = create_autospec(PrebuiltWorkflowRegistry, instance=True)
    registry.get.side_effect = workflows.get
    registry.names.side_effect = lambda: sorted(workflows)
    return registry


def _no_ledger_registry() -> Any:
    """A real registry with no run ledger — the CLI arm of the claim check."""
    registry = RecordingRegistry()
    assert registry.run_ledger is None
    return registry


def _patch_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """A spec'd pool connection for claim_resume's advisory-lock branch —
    the lock section needs a transaction and a cursor, nothing else."""
    from contextlib import asynccontextmanager

    import psycopg

    cursor = create_autospec(psycopg.AsyncCursor, instance=True)

    async def _execute(*_args: Any, **_kwargs: Any) -> None:
        pass

    cursor.execute.side_effect = _execute
    cursor.__aenter__.return_value = cursor

    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.cursor.return_value = cursor

    @asynccontextmanager
    async def _transaction() -> Any:
        yield conn

    conn.transaction.side_effect = _transaction

    from src.server.database import pool as pool_mod

    @asynccontextmanager
    async def _get_db_connection() -> Any:
        yield conn

    monkeypatch.setattr(pool_mod, "get_db_connection", _get_db_connection)


def _tool_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    CapturingDriver.specs = []
    _patch_pool(monkeypatch)
    tool_module = __import__(
        "ptc_agent.agent.middleware.background_subagent.workflow.tool",
        fromlist=["WorkflowDriver"],
    )
    monkeypatch.setattr(tool_module, "WorkflowDriver", CapturingDriver.capture)

    async def _spawn(mw: Any, task: Any, runner: Any, **kwargs: Any) -> None:
        pass

    monkeypatch.setattr(tool_module, "spawn_task_writer", _spawn)
    monkeypatch.setattr(
        tool_module,
        "get_config",
        lambda: {"metadata": {"run_id": "launch-1"}, "configurable": {"user_id": "user-1"}},
    )
    monkeypatch.setattr(
        "src.config.settings.get_workflow_orchestration_config",
        lambda: WorkflowOrchestrationConfig(),
    )


def _run_dir(task_id: str) -> str:
    return f".agents/threads/short-1/workflows/{task_id}"


@pytest.mark.asyncio
async def test_workflow_resume_refused_while_old_run_still_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two workers must never run the same logical run: an open ledger row
    for the resumed id refuses the launch."""
    _tool_environment(monkeypatch)
    from ptc_agent.agent.middleware.background_subagent.workflow.tool import (
        create_run_workflow_tool,
    )

    script = _script("return 1;")
    backend = FakeBackend({f"{_run_dir('task-old-9')}/workflow.js": script})
    dispatcher = make_tool_dispatcher()
    dispatcher.registry.run_ledger = make_ledger([{"task_id": "task-old-9"}])

    tool = create_run_workflow_tool(
        dispatcher=dispatcher,
        backend=backend,
        thread_id="thread-1",
        short_thread_id="short-1",
        store=None,
        user_id="user-1",
        prebuilt_workflows=make_prebuilt({"journal-test": script}),
    )
    message = await tool.coroutine(workflow="journal-test", params={}, resume="task-old-9")
    assert "still in progress" in message
    assert not CapturingDriver.specs, "a refused resume must start no run"


@pytest.mark.asyncio
async def test_workflow_resume_launches_with_journal_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _tool_environment(monkeypatch)
    from ptc_agent.agent.middleware.background_subagent.workflow.tool import (
        create_run_workflow_tool,
    )

    script = _script("return 1;")
    backend = make_fs_backend({f"{_run_dir('task-old-9')}/workflow.js": script})
    dispatcher = make_tool_dispatcher()
    dispatcher.registry.run_ledger = make_ledger([])  # terminal everywhere

    tool = create_run_workflow_tool(
        dispatcher=dispatcher,
        backend=backend,
        thread_id="thread-1",
        short_thread_id="short-1",
        store=None,
        user_id="user-1",
        prebuilt_workflows=make_prebuilt({"journal-test": script}),
    )
    message = await tool.coroutine(
        workflow="journal-test",
        params={"progress_path": "research/2026-10-23-ic/.progress.json"},
        resume="task-old-9",
    )
    assert "started" in message
    spec = CapturingDriver.specs[-1]
    assert spec.journal_source == _run_dir("task-old-9")
    assert spec.progress_path == "research/2026-10-23-ic/.progress.json"


@pytest.mark.asyncio
async def test_workflow_resume_refused_on_script_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old run's launch-time snapshot is the identity of a resume: a
    different script refuses rather than replaying mismatched prompts."""
    _tool_environment(monkeypatch)
    from ptc_agent.agent.middleware.background_subagent.workflow.tool import (
        create_run_workflow_tool,
    )

    script = _script("return 1;")
    backend = make_fs_backend({f"{_run_dir('task-old-9')}/workflow.js": _script("return 2;")})
    dispatcher = make_tool_dispatcher()
    dispatcher.registry.run_ledger = make_ledger([])

    tool = create_run_workflow_tool(
        dispatcher=dispatcher,
        backend=backend,
        thread_id="thread-1",
        short_thread_id="short-1",
        store=None,
        user_id="user-1",
        prebuilt_workflows=make_prebuilt({"journal-test": script}),
    )
    message = await tool.coroutine(workflow="journal-test", params={}, resume="task-old-9")
    assert "workflow.js" in message and "differs" in message
    assert not CapturingDriver.specs


# ------------------------------------------------- round-2 runtime invariants


@pytest.mark.asyncio
async def test_workflow_resume_refused_when_another_run_already_resumes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first resume produced a NEW task id, so "old id still open" cannot
    catch a second resumer: the guard reads each open run's journal for a
    ``resumed_from`` pointing at the same source."""
    _tool_environment(monkeypatch)
    from ptc_agent.agent.middleware.background_subagent.workflow.tool import (
        create_run_workflow_tool,
    )

    script = _script("return 1;")
    old_run = "task-old-9"
    live_resumer = "task-live-1"
    backend = make_fs_backend(
        {
            f"{_run_dir(old_run)}/workflow.js": script,
            f"{_run_dir(live_resumer)}/journal/支线.json": json.dumps(
                {
                    "label": "支线",
                    "dispatches": [
                        {
                            "label": "支线",
                            "status": "ok",
                            "resumed_from": _run_dir(old_run),
                        }
                    ],
                },
                ensure_ascii=False,
            ),
        }
    )
    dispatcher = make_tool_dispatcher()
    dispatcher.registry.run_ledger = make_ledger([{"task_id": live_resumer}])

    tool = create_run_workflow_tool(
        dispatcher=dispatcher,
        backend=backend,
        thread_id="thread-1",
        short_thread_id="short-1",
        store=None,
        user_id="user-1",
        prebuilt_workflows=make_prebuilt({"journal-test": script}),
    )
    message = await tool.coroutine(workflow="journal-test", params={}, resume=old_run)
    assert "already resuming" in message
    assert not CapturingDriver.specs


@pytest.mark.asyncio
async def test_concurrent_dispatches_cannot_exceed_the_cap() -> None:
    """The replay lookup awaits between the admission check and the increment;
    the re-check right before the increment is what holds the cap under
    concurrent agent() calls."""
    driver, dispatcher, _ = await _make_driver(
        make_fs_backend(),
        behaviors=[Immediate({"success": True, "result": "one"})],
    )
    driver.spec.caps.max_dispatches_per_run = 1

    async def _call(tag: str) -> Any:
        try:
            return await driver.agent(f"prompt-{tag}", {"label": f"L-{tag}"})
        except Exception as error:  # WorkflowHostError leaves as an exception here
            return error

    first, second = await asyncio.gather(_call("a"), _call("b"))
    assert not isinstance(first, Exception), first
    assert isinstance(second, Exception), "the second concurrent dispatch must hit the cap"
    assert len(dispatcher.calls) == 1


@pytest.mark.asyncio
async def test_journal_error_is_sanitized_and_clipped() -> None:
    """A failed child's journal entry carries to_record's sanitized, clipped
    error — never the raw upstream exception text (this file is workspace
    data the agent reads)."""
    huge = "x" * 9000
    driver, _, backend = await _make_driver(
        make_fs_backend(), behaviors=[Fail(f"boom {huge}")]
    )
    await driver.agent("explode please", {"label": "支线"})

    journal = json.loads(
        backend.writes[f".agents/threads/short-1/workflows/{driver.wf_task_id}/journal/支线.json"]
    )
    outcome = journal["dispatches"][-1]
    assert outcome["status"] != "ok"
    assert outcome["error"] is not None
    # to_record clips to ~4000 bytes (plus its truncation marker); the raw
    # 9000-char upstream text must not have ridden along.
    assert len(outcome["error"]) < 4100, "the journal error must be the clipped copy"
    assert len(outcome["error"]) < len("boom ") + len(huge)


@pytest.mark.asyncio
async def test_unverifiable_artifact_makes_the_entry_non_replayable() -> None:
    """A child that declares a file that is not on disk is a partial
    dispatch (R3a #5): journaled partial and non-replayable — a later resume
    re-dispatches rather than trusting a pin of nothing."""
    payload = {"files": ["research/gone.md"], "summary": "declared"}
    backend = make_fs_backend()  # no research/gone.md on disk
    driver, dispatcher, _ = await _make_driver(
        backend, behaviors=[Immediate({"success": True, "result": json.dumps(payload)})]
    )
    schema = {
        "type": "object",
        "properties": {"files": {"type": "array", "items": {"type": "string"}}},
        "required": ["files"],
    }

    import ptc_agent.agent.middleware.background_subagent.workflow.driver as driver_mod

    def _extract(result: Any) -> tuple[bool, str]:
        return True, json.dumps(payload)

    original = driver_mod.extract_result_content
    driver_mod.extract_result_content = _extract
    try:
        value = await driver.agent("declare and fail to hash", {"label": "支线", "schema": schema})
    finally:
        driver_mod.extract_result_content = original
    assert value is None

    journal = json.loads(
        backend.writes[f".agents/threads/short-1/workflows/{driver.wf_task_id}/journal/支线.json"]
    )
    outcome = journal["dispatches"][-1]
    assert outcome["status"] == "partial"
    assert outcome["replayable"] is False
    assert outcome["artifacts"] == []

    # And a resume of this run re-dispatches instead of replaying it.
    replay = await driver._journal.find_replayable("支线", "declare and fail to hash")
    assert replay is None


def test_declared_artifact_paths_reads_both_spelling() -> None:
    """Children declare artifacts as plural ``files`` (paths, ``path|sha``
    pairs, objects) or the singular ``file`` of a single-deliverable child —
    the journal reads both, pipe payloads by their path half."""
    from src.dalton.workflows.journal import declared_artifact_paths

    assert declared_artifact_paths(
        {"files": ["a.md|deadbeef", "b.md", {"path": "c.md"}], "summary": "s"}
    ) == ["a.md", "b.md", "c.md"]
    assert declared_artifact_paths({"file": "plan.md"}) == ["plan.md"]
    assert declared_artifact_paths({"file": {"path": "screen.json"}}) == ["screen.json"]
    assert declared_artifact_paths({"summary": "no declaration"}) == []
    assert declared_artifact_paths("plain text") == []


# ------------------------------------------------- round-3 resume invariants


@pytest.mark.asyncio
async def test_second_resume_refused_even_with_zero_replay_hits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The claim lands at admission, not at the first replayed dispatch: the
    first resume may not have dispatched anything yet (the driver here never
    runs), and the second resume of the same old run is still refused."""
    _tool_environment(monkeypatch)
    from ptc_agent.agent.middleware.background_subagent.workflow.tool import (
        create_run_workflow_tool,
    )

    script = _script("return 1;")
    old_run = "task-old-9"
    backend = make_fs_backend({f"{_run_dir(old_run)}/workflow.js": script})
    dispatcher = make_tool_dispatcher()
    dispatcher.registry.run_ledger = make_ledger([])

    tool = create_run_workflow_tool(
        dispatcher=dispatcher,
        backend=backend,
        thread_id="thread-1",
        short_thread_id="short-1",
        store=None,
        user_id="user-1",
        prebuilt_workflows=make_prebuilt({"journal-test": script}),
    )
    first = await tool.coroutine(workflow="journal-test", params={}, resume=old_run)
    assert "started" in first
    # Zero journal entries exist for the new run — no dispatch ever replayed.
    markers = [p for p in backend.writes if p.endswith("/resume.json")]
    assert markers, "the claim marker must land at admission"
    assert old_run in backend.writes[markers[0]]

    # The first resume's run is now the one open run in the ledger; a second
    # resume of the same source is refused on the marker alone.
    new_task_id = CapturingDriver.specs[-1].run_task.task_id

    async def _open_rows() -> list[dict[str, Any]]:
        return [{"task_id": new_task_id}]

    dispatcher.registry.run_ledger.list_open_workflow_runs.side_effect = _open_rows
    message = await tool.coroutine(workflow="journal-test", params={}, resume=old_run)
    assert "already resuming" in message, message


@pytest.mark.asyncio
async def test_replayed_entries_stay_replayable_across_two_interruptions() -> None:
    """A replayed dispatch is journaled into the new run with its artifact
    pins and replayable=true, so a second interruption resumes off the second
    run's journal — the chain never degrades."""
    prompt = "the same work"
    digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()

    async def _journal_for(source: str | None) -> tuple[WorkflowJournal, FakeBackend]:
        backend = make_fs_backend(
            {"research/note.md": "证据" * 100}
            if source is None
            else {
                "research/note.md": "证据" * 100,
                f"{source}/journal/支线.json": json.dumps(
                    {
                        "label": "支线",
                        "dispatches": [
                            {
                                "label": "支线",
                                "prompt_sha256": digest,
                                "status": "ok",
                                "result": {"files": ["research/note.md"]},
                                "result_kind": "parsed",
                                "artifacts": [
                                    {
                                        "path": "research/note.md",
                                        "sha256": hashlib.sha256(
                                            ("证据" * 100).encode("utf-8")
                                        ).hexdigest(),
                                    }
                                ],
                                "replayable": True,
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
            }
        )
        journal = WorkflowJournal(
            backend,
            base_rel=".agents/threads/short-1/workflows/run-current",
            run_id="run-current",
            workflow="w",
            journal_source=source,
        )
        return journal, backend

    # First interruption: run-1 replays from the original run.
    original = ".agents/threads/short-1/workflows/run-original"
    j1, b1 = await _journal_for(original)
    entry = await j1.find_replayable("支线", prompt)
    assert entry is not None
    await j1.record_replay(entry, seq=0, label="支线", phase=None)
    # Run-1's journal now carries the replay with its pins and qualification.
    replay_doc = json.loads(b1.writes[".agents/threads/short-1/workflows/run-current/journal/支线.json"])
    replay = replay_doc["dispatches"][-1]
    assert replay["replayable"] is True
    assert replay["artifacts"], "the replay must carry its artifact pins"

    # Second interruption: run-2 resumes off run-1's journal and replays
    # again — same label+prompt, artifacts unchanged.
    run1_dir = ".agents/threads/short-1/workflows/run-current"
    b1.files[run1_dir + "/journal/支线.json"] = b1.writes[run1_dir + "/journal/支线.json"]
    j2 = WorkflowJournal(
        b1,
        base_rel=".agents/threads/short-1/workflows/run-second",
        run_id="run-second",
        workflow="w",
        journal_source=run1_dir,
    )
    entry2 = await j2.find_replayable("支线", prompt)
    assert entry2 is not None, "the second resume must still replay the dispatch"
    assert entry2["result"] == {"files": ["research/note.md"]}


# ------------------------------------------------- round-4 invariants


@pytest.mark.asyncio
async def test_commands_run_in_the_workspace_folder() -> None:
    """The backend's aexecute runs at the computer root; every command the
    journal issues must carry the cd-into-workspace prefix, or its
    workspace-relative paths resolve against the wrong directory."""
    from src.dalton.workflows.journal import digest_paths

    backend = make_fs_backend({"research/note.md": "x" * 50})
    backend.root_dir = "/computer-root"
    backend.workspace_dir = "workspaces/META"
    await digest_paths(backend, ["research/note.md"])
    command = backend.aexecute.call_args.args[0]
    assert command.startswith("cd workspaces/META && "), command


@pytest.mark.asyncio
async def test_check_done_commands_run_in_the_workspace_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.tools import check_done_tools

    backend = _make_backend_probe()
    _patch_knowledge_ok(monkeypatch)
    _patch_verdicts_ok(monkeypatch)
    await check_done_tools.run_check_done(
        workflow="initial-coverage",
        params={"ticker": "META", "workspace_dir": ".", "as_of": "2026-10-23"},
        backend=backend,
        workspace_id="ws-1",
    )
    commands = [call.args[0] for call in backend.aexecute.call_args_list]
    assert commands
    for command in commands:
        assert command.startswith("cd workspaces/META && "), command


def _make_backend_probe() -> Any:
    """A spec'd backend whose root_dir and workspace_dir differ, serving the
    full initial-coverage artifact set (mirrors test_check_done fixtures)."""
    from tests.unit.dalton.test_check_done import _full_files

    backend = create_autospec(SandboxBackend, instance=True)
    files = _full_files()
    import time as _time

    async def _aread_text(path: str) -> str | None:
        return files.get(path)

    async def _aglob(pattern: str, path: str = ".") -> list[str]:
        from fnmatch import fnmatch as _fn

        return [k for k in files if _fn(k, pattern)]

    async def _aexecute(command: str, *, timeout: int | None = None) -> Any:
        class _R:
            def __init__(self, out: str, code: int) -> None:
                self.output, self.exit_code = out, code

        body = command.removeprefix("cd workspaces/META && ")
        if body.startswith("wc -c"):
            target = files.get(body.removeprefix("wc -c < ").strip())
            return _R("0" if target is None else str(len(target.encode())), 0 if target else 1)
        if body.startswith("stat -c %Y"):
            return _R(str(int(_time.time())), 0)
        return _R("ok", 0)

    backend.aread_text.side_effect = _aread_text
    backend.aglob_paths.side_effect = _aglob
    backend.aexecute.side_effect = _aexecute
    backend.root_dir = "/computer-root"
    backend.workspace_dir = "workspaces/META"
    return backend


def _patch_knowledge_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.dalton.test_check_done import IC_DOCS, _patch_knowledge

    _patch_knowledge(monkeypatch, IC_DOCS)


def _patch_verdicts_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.dalton.test_check_done import _patch_verdicts, _verdict_row

    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])


@pytest.mark.asyncio
async def test_resume_marker_read_failure_refuses_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inside the lock, an OPEN run's marker that cannot be read is a
    refusal: the read was attempted, and no new marker was written."""
    from src.dalton.workflows.journal import ResumeRefused, claim_resume

    # One open run whose marker read explodes on a spec'd backend.
    backend = create_autospec(SandboxBackend, instance=True)

    async def _aread_text(path: str) -> str | None:
        if path.endswith("resume.json"):
            raise OSError("transport glitch")
        return None

    backend.aread_text.side_effect = _aread_text

    registry = _no_ledger_registry()
    await registry.register(
        tool_call_id="live-open",
        description="live",
        prompt="p",
        subagent_type="workflow",
        run_id=None,
    )
    # A no-ledger registry exposes pending tasks via get_all_tasks — the
    # registered workflow task above is exactly that.

    _patch_pool(monkeypatch)
    with pytest.raises(ResumeRefused, match="refuse to resume"):
        await claim_resume(
            backend,
            registry,
            source_dir=".agents/threads/short-1/workflows/old",
            resume="old",
            marker_path=".agents/threads/short-1/workflows/new/resume.json",
            run_dir_for=lambda task_id: f".agents/threads/short-1/workflows/{task_id}",
        )
    backend.aread_text.assert_called()
    backend.awrite_text.assert_not_called()


@pytest.mark.asyncio
async def test_resume_after_admission_failure_aborts_the_admitted_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A claim refusal lands AFTER the ledger row exists — the cleanup must
    settle it through `_abort_admitted_run` (fence released, row terminal),
    never `discard_unstarted`, which refuses admitted runs."""
    _tool_environment(monkeypatch)
    import src.dalton.workflows.journal as journal_mod
    from ptc_agent.agent.middleware.background_subagent.workflow.tool import (
        create_run_workflow_tool,
    )

    script = _script("return 1;")
    backend = make_fs_backend({f"{_run_dir('task-old-9')}/workflow.js": script})
    dispatcher = make_tool_dispatcher()
    dispatcher.registry.run_ledger = make_ledger([])

    async def _refuse(*_args: Any, **_kwargs: Any) -> None:
        raise journal_mod.ResumeRefused("cannot resume: already resuming")

    monkeypatch.setattr(journal_mod, "claim_resume", _refuse)
    tool = create_run_workflow_tool(
        dispatcher=dispatcher,
        backend=backend,
        thread_id="thread-1",
        short_thread_id="short-1",
        store=None,
        user_id="user-1",
        prebuilt_workflows=make_prebuilt({"journal-test": script}),
    )
    message = await tool.coroutine(workflow="journal-test", params={}, resume="task-old-9")
    assert "cannot resume" in message
    dispatcher.middleware._abort_admitted_run.assert_awaited()


# ------------------------------------------------- round-6 invariants


@pytest.mark.asyncio
async def test_marker_existence_decided_by_probe_not_path_membership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """aglob answers in ABSOLUTE paths while the marker path is relative —
    the membership check could never fire. Existence now comes from a
    workspace probe: aread_text None + exists → refusal."""
    from src.dalton.workflows.journal import ResumeRefused, _read_marker

    backend = create_autospec(SandboxBackend, instance=True)

    async def _aread_text(path: str) -> str | None:
        return None  # empty file / non-UTF-8 on the generic layer

    async def _aglob(pattern: str, path: str = ".") -> list[str]:
        # Production shape: absolute paths, so a naive membership check fails.
        return [f"/computer-root/workspaces/META/{pattern}"]

    class _Response:
        output = ""
        exit_code = 0  # test -e: the marker IS there

    async def _aexecute(command: str, *, timeout: int | None = None) -> Any:
        assert command.startswith("cd "), "the probe must cd into the workspace"
        assert "__EXISTS__" in command and "__ABSENT__" in command

        class _Sentinel:
            output = "__EXISTS__"  # test -e: the marker IS there
            exit_code = 0

        return _Sentinel()

    backend.aread_text.side_effect = _aread_text
    backend.aglob_paths.side_effect = _aglob
    backend.aexecute.side_effect = _aexecute
    backend.workspace_dir = "workspaces/META"

    with pytest.raises(ResumeRefused, match="unreadable"):
        await _read_marker(backend, ".agents/threads/s/workflows/r/resume.json")
    backend.aexecute.assert_called()


@pytest.mark.asyncio
async def test_resume_index_glob_failure_refuses_instead_of_empty() -> None:
    """An unlistable source journal must refuse — an empty index would
    re-dispatch every step the dead run already finished."""
    from src.dalton.workflows.journal import ResumeRefused, WorkflowJournal

    backend = create_autospec(SandboxBackend, instance=True)

    async def _aglob(pattern: str, path: str = ".") -> list[str]:
        raise OSError("listing unavailable")

    backend.aglob_paths.side_effect = _aglob
    journal = WorkflowJournal(
        backend,
        base_rel=".agents/threads/s/workflows/now",
        run_id="now",
        workflow="w",
        journal_source=".agents/threads/s/workflows/old",
    )
    with pytest.raises(ResumeRefused, match="refuse to resume"):
        await journal._load_resume_index()


@pytest.mark.asyncio
async def test_listed_journal_file_read_failure_refuses() -> None:
    """journal_entries lists files but one read fails → None → admission
    refuses (never a silent skip that reads as 'no entries')."""
    from src.dalton.workflows.journal import journal_entries

    backend = create_autospec(SandboxBackend, instance=True)

    async def _aglob(pattern: str, path: str = ".") -> list[str]:
        return [".agents/threads/s/workflows/old/journal/a.json"]

    async def _aread_text(path: str) -> str | None:
        raise OSError("transport glitch")

    backend.aglob_paths.side_effect = _aglob
    backend.aread_text.side_effect = _aread_text
    from src.dalton.workflows.journal import ResumeRefused

    with pytest.raises(ResumeRefused, match="journal file read failed"):
        await journal_entries(backend, ".agents/threads/s/workflows/old")


@pytest.mark.asyncio
async def test_listed_journal_none_readable_returns_none() -> None:
    """Files listed, not one parses as a journal — 'cannot verify', not
    'nothing recorded'."""
    from src.dalton.workflows.journal import journal_entries

    backend = create_autospec(SandboxBackend, instance=True)

    async def _aglob(pattern: str, path: str = ".") -> list[str]:
        return [
            ".agents/threads/s/workflows/old/journal/a.json",
            ".agents/threads/s/workflows/old/journal/b.json",
        ]

    async def _aread_text(path: str) -> str | None:
        return None  # present-but-unreadable shape

    async def _aexecute(command: str, *, timeout: int | None = None) -> Any:
        class _Response:
            output = ""
            exit_code = 1  # test -e: absent after all

        return _Response()

    backend.aglob_paths.side_effect = _aglob
    backend.aread_text.side_effect = _aread_text
    backend.aexecute.side_effect = _aexecute
    from src.dalton.workflows.journal import ResumeRefused

    # Item 3: ONE listed file that cannot be read is a refusal — there is no
    # aggregate "none readable" outcome any more.
    with pytest.raises(ResumeRefused, match="unreadable"):
        await journal_entries(backend, ".agents/threads/s/workflows/old")


# ------------------------------------------------- round-7 invariants


@pytest.mark.asyncio
async def test_probe_nonzero_exit_refuses() -> None:
    """The sentinel probe's command fails (exit_code=1, e.g. a failed cd):
    a read failure, never a pass as 'absent'."""
    from src.dalton.workflows.journal import ResumeRefused, _probe_exists

    backend = create_autospec(SandboxBackend, instance=True)

    async def _aexecute(command: str, *, timeout: int | None = None) -> Any:
        return ExecuteResponse(output="", exit_code=1, truncated=False)

    backend.aexecute.side_effect = _aexecute
    backend.workspace_dir = "workspaces/META"
    with pytest.raises(ResumeRefused, match="exited 1|probe failed"):
        await _probe_exists(backend, ".agents/threads/s/workflows/r/resume.json")


@pytest.mark.asyncio
async def test_probe_missing_sentinel_refuses() -> None:
    """Exit 0 but no sentinel in the output (a mangled echo): refusal."""
    from src.dalton.workflows.journal import ResumeRefused, _probe_exists

    backend = create_autospec(SandboxBackend, instance=True)

    async def _aexecute(command: str, *, timeout: int | None = None) -> Any:
        return ExecuteResponse(output="", exit_code=0, truncated=False)

    backend.aexecute.side_effect = _aexecute
    with pytest.raises(ResumeRefused, match="no sentinel"):
        await _probe_exists(backend, "x/resume.json")


@pytest.mark.asyncio
async def test_one_unreadable_journal_file_among_readable_refuses() -> None:
    """Two listed files, one reads fine and one answers None: the resume
    refuses on the single unreadable file."""
    from src.dalton.workflows.journal import ResumeRefused, journal_entries

    backend = create_autospec(SandboxBackend, instance=True)

    async def _aglob(pattern: str, path: str = ".") -> list[str]:
        return [
            ".agents/threads/s/workflows/old/journal/ok.json",
            ".agents/threads/s/workflows/old/journal/bad.json",
        ]

    good = json.dumps({"label": "支线", "dispatches": [{"label": "支线", "status": "ok"}]})

    async def _aread_text(path: str) -> str | None:
        if path.endswith("bad.json"):
            return None  # present-but-unreadable shape
        return good

    backend.aglob_paths.side_effect = _aglob
    backend.aread_text.side_effect = _aread_text
    with pytest.raises(ResumeRefused, match="bad.json"):
        await journal_entries(backend, ".agents/threads/s/workflows/old")


@pytest.mark.asyncio
async def test_resume_index_single_unreadable_file_refuses() -> None:
    """The replay-index loader applies the same rule: one unreadable listed
    file refuses the resume instead of skipping it."""
    from src.dalton.workflows.journal import ResumeRefused, WorkflowJournal

    backend = create_autospec(SandboxBackend, instance=True)

    async def _aglob(pattern: str, path: str = ".") -> list[str]:
        return [".agents/threads/s/workflows/old/journal/a.json"]

    async def _aread_text(path: str) -> str | None:
        return None  # unreadable

    backend.aglob_paths.side_effect = _aglob
    backend.aread_text.side_effect = _aread_text
    journal = WorkflowJournal(
        backend,
        base_rel=".agents/threads/s/workflows/now",
        run_id="now",
        workflow="w",
        journal_source=".agents/threads/s/workflows/old",
    )
    with pytest.raises(ResumeRefused, match="unreadable"):
        await journal._load_resume_index()


@pytest.mark.asyncio
async def test_state_query_results_are_never_replayable() -> None:
    """The final-model resolver answers {path, sha256} about the disk *now*:
    its journal entry must not be replayed, or a version saved after the
    interruption would be missed on resume."""
    from src.dalton.workflows.journal import artifact_records

    backend = create_autospec(SandboxBackend, instance=True)

    assert await artifact_records(backend, {"path": "model/META-model-v02.xlsx", "sha256": "a" * 64}) is None
    backend.aread_text.assert_not_called()


@pytest.mark.asyncio
async def test_schema_retry_success_is_journaled_under_the_original_prompt() -> None:
    """A child whose first answer fails the schema and whose retry succeeds is
    journaled under the logical call's prompt, so a resume (which looks up by
    that prompt) can replay it instead of dispatching the write again."""
    good = {"files": ["research/note.md"], "summary": "written"}
    driver, dispatcher, backend = await _make_driver(
        make_fs_backend({"research/note.md": "证据" * 100}),
        behaviors=[
            Immediate({"success": True, "result": "not json"}),
            Immediate({"success": True, "result": json.dumps(good)}),
        ],
    )
    schema = {
        "type": "object",
        "properties": {"files": {"type": "array", "items": {"type": "string"}}},
        "required": ["files"],
    }
    answers = iter([(True, "not json"), (True, json.dumps(good))])

    def fake_extract(result: Any) -> tuple[bool, str]:
        return next(answers)

    import ptc_agent.agent.middleware.background_subagent.workflow.driver as driver_mod

    original = driver_mod.extract_result_content
    driver_mod.extract_result_content = fake_extract
    try:
        value = await driver.agent("do the work", {"label": "支线", "schema": schema})
    finally:
        driver_mod.extract_result_content = original

    assert value == good
    assert len(dispatcher.calls) == 2, "the first answer must have been retried"
    journal = json.loads(
        backend.writes[".agents/threads/short-1/workflows/" + driver.wf_task_id + "/journal/支线.json"]
    )
    ok_entries = [entry for entry in journal["dispatches"] if entry["status"] == "ok"]
    assert ok_entries, journal
    # Every record of this call (first pending, failed first answer, retried
    # success) carries the one key resume looks up — the validated logical
    # prompt — never the retry prompt with its schema-error preamble.
    keys = {entry["prompt_sha256"] for entry in journal["dispatches"]}
    assert len(keys) == 1, journal["dispatches"]


# ------------------------------------------- checkpoint replay of a resume call
# The parent turn re-executes the SAME RunWorkflow(resume=...) call from a
# checkpoint (same tool_call_id) after the run it started has claimed the
# resume and replayed dispatches: it reconnects to that run instead of being
# refused as "another resumer".


def _resume_tool(backend: Any, dispatcher: Any, script: str) -> Any:
    from ptc_agent.agent.middleware.background_subagent.workflow.tool import (
        create_run_workflow_tool,
    )

    return create_run_workflow_tool(
        dispatcher=dispatcher,
        backend=backend,
        thread_id="thread-1",
        short_thread_id="short-1",
        store=None,
        user_id="user-1",
        prebuilt_workflows=make_prebuilt({"journal-test": script}),
    )


@pytest.mark.asyncio
async def test_checkpoint_reexecution_of_same_resume_call_reconnects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _tool_environment(monkeypatch)
    script = _script("return 1;")
    old_run = "task-old-9"
    backend = make_fs_backend({f"{_run_dir(old_run)}/workflow.js": script})
    dispatcher = make_tool_dispatcher()
    dispatcher.registry.run_ledger = make_ledger([])
    tool = _resume_tool(backend, dispatcher, script)

    first = await tool.coroutine(
        workflow="journal-test", params={}, resume=old_run, tool_call_id="call-resume-1"
    )
    first_text = first.content if isinstance(first, ToolMessage) else first
    assert "started" in str(first_text)
    new_task = CapturingDriver.specs[-1].run_task
    marker = json.loads(backend.files[f"{_run_dir(new_task.task_id)}/resume.json"])
    assert marker["tool_call_id"] == "call-resume-1"
    assert marker["task_id"] == new_task.task_id

    # The started run is now open in the ledger and has replayed a dispatch
    # from the old run — exactly what a competing resumer would look like.
    backend.files[f"{_run_dir(new_task.task_id)}/journal/支线.json"] = json.dumps(
        {
            "label": "支线",
            "dispatches": [{"label": "支线", "status": "ok", "resumed_from": _run_dir(old_run)}],
        },
        ensure_ascii=False,
    )

    async def _open_rows() -> list[dict[str, Any]]:
        return [{"task_id": new_task.task_id}]

    dispatcher.registry.run_ledger.list_open_workflow_runs.side_effect = _open_rows

    again = await tool.coroutine(
        workflow="journal-test", params={}, resume=old_run, tool_call_id="call-resume-1"
    )
    again_text = str(again.content if isinstance(again, ToolMessage) else again)
    assert "already active" in again_text, again_text
    assert new_task.display_id in again_text
    assert "already resuming" not in again_text
    assert len(CapturingDriver.specs) == 1, "the re-execution must not start a second run"

    # A DIFFERENT call resuming the same old run is still refused.
    other = await tool.coroutine(
        workflow="journal-test", params={}, resume=old_run, tool_call_id="call-resume-2"
    )
    other_text = str(other.content if isinstance(other, ToolMessage) else other)
    assert "already resuming" in other_text, other_text
    assert len(CapturingDriver.specs) == 1


@pytest.mark.asyncio
async def test_claim_by_same_claimant_is_not_a_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cross-worker replay of the same call: the open run's marker names the
    same tool_call_id, so neither the source check nor the claim refuses —
    while a different claimant is refused on the same marker."""
    from src.dalton.workflows.journal import (
        ResumeRefused,
        claim_resume,
        resolve_resume_source,
    )

    script = _script("return 1;")
    old_dir = _run_dir("task-old-9")
    live_dir = _run_dir("task-live-1")
    backend = make_fs_backend(
        {
            f"{old_dir}/workflow.js": script,
            f"{live_dir}/resume.json": json.dumps(
                {"resumed_from": old_dir, "claimed_at": 1.0, "tool_call_id": "call-a", "task_id": "task-live-1"}
            ),
            f"{live_dir}/journal/支线.json": json.dumps(
                {"label": "支线", "dispatches": [{"label": "支线", "status": "ok", "resumed_from": old_dir}]},
                ensure_ascii=False,
            ),
        }
    )
    registry = RecordingRegistry()
    registry.run_ledger = make_ledger([{"task_id": "task-live-1"}])
    _patch_pool(monkeypatch)
    common = {"source_dir": old_dir, "resume": "task-old-9", "run_dir_for": _run_dir}

    assert (
        await resolve_resume_source(backend, registry, script=script, claimant="call-a", **common)
        == old_dir
    )
    await claim_resume(
        backend,
        registry,
        marker_path=f"{_run_dir('task-new-2')}/resume.json",
        claimant="call-a",
        task_id="task-new-2",
        **common,
    )

    with pytest.raises(ResumeRefused, match="already resuming"):
        await resolve_resume_source(backend, registry, script=script, claimant="call-b", **common)
    with pytest.raises(ResumeRefused, match="already resuming"):
        await claim_resume(
            backend,
            registry,
            marker_path=f"{_run_dir('task-new-3')}/resume.json",
            claimant="call-b",
            task_id="task-new-3",
            **common,
        )


# ------------------------------------------------- round 4: the real workflow.js
# The complete repair chain with the shipped script: the engine runs
# workflows/initial-coverage/workflow.js with the real driver as host —
# journal, replay admission and dispatch all live — and a spec'd dispatcher
# answers children BY LABEL (the test_workflows_js.py CapturingHost shape,
# one level down, where the child also writes what it declares).

REPO_ROOT = Path(__file__).resolve().parents[3]

_GENERIC_OUT = {
    "files": ["research/generic.md"],
    "summary": "done",
    "sha256": "a" * 64,
    "underwriting_version": 1,
}

# The default child must be as honest as a real one: it declares
# research/generic.md, so it writes it too (R3a #5 made a declared-but-
# unwritten file a partial dispatch, not an ok answer). Built per dispatch —
# ``Writes`` is defined further down this module.
def _generic_writes(_prompt, _backend):
    files = list(_GENERIC_OUT["files"])
    uw_rel = "./research/2026-10-23-ic/underwriting-summary.md"
    if uw_rel in getattr(_backend, "files", {}):
        files.append(uw_rel)
    return Writes(
        _ok({**_GENERIC_OUT, "files": files}),
        {"research/generic.md": "generic 产物"},
    )


@dataclass
class Writes:
    """A child answer that also writes files into the store first — what a
    real evidence child does before returning its JSON."""

    result: dict[str, Any]
    writes: dict[str, str] = field(default_factory=dict)


def _ok(payload: Any) -> dict[str, Any]:
    return {"success": True, "result": json.dumps(payload, ensure_ascii=False)}


def _probe_answer(prompt: str, backend: Any = None) -> Immediate:
    """The 支线核验 child: every probed file is on disk, one ``path|ok`` per
    ``- path（至少 N 字节）`` prompt line."""
    paths = [
        line[2:].split("（")[0].strip()
        for line in prompt.splitlines()
        if line.startswith("- ") and "|" not in line
    ]
    return Immediate(_ok({"files": [f"{path}|ok" for path in paths]}))


def make_label_dispatcher(
    registry: RecordingRegistry,
    backend: Any,
    by_label: dict[str, Any],
    *,
    default: Any,
) -> Any:
    """A spec'd ``SubagentDispatcher`` answering by the dispatch's label;
    callable behaviors receive ``(prompt, backend)`` — sync or async — and
    ``Writes`` behaviors write into the backend before answering."""
    from ptc_agent.agent.middleware.background_subagent.dispatch import (
        SubagentDispatcher,
    )
    from ptc_agent.agent.middleware.background_subagent.middleware import (
        BackgroundSubagentMiddleware,
    )

    dispatcher = create_autospec(SubagentDispatcher, instance=True)
    middleware = create_autospec(BackgroundSubagentMiddleware, instance=True)
    middleware.registry = registry
    dispatcher.middleware = middleware
    dispatcher.registry = registry
    dispatcher.subagent_types = ["general-purpose", "dalton-evidence", "dalton-reviewer"]
    calls: list[dict[str, Any]] = []

    async def _dispatch(**kwargs: Any) -> Any:
        label = str(kwargs.get("description") or "")
        calls.append(kwargs)
        behavior = by_label.get(label, default)
        if callable(behavior) and not isinstance(behavior, Immediate):
            called = behavior(str(kwargs["prompt"]), backend)
            if isawaitable(called):
                called = await called
            behavior = called
        assert behavior is not None, f"unexpected dispatch label: {label}"
        payload = behavior.result
        if isinstance(behavior, Writes):
            for path, content in behavior.writes.items():
                await backend.awrite_text(path, content)
        task = await registry.register(
            tool_call_id=f"child-{len(calls)}",
            description=label,
            prompt=kwargs["prompt"],
            subagent_type=kwargs["subagent_type"],
            run_id=kwargs["run_id"],
        )
        task.per_call_records = []

        async def _finish() -> Any:
            return _as_writer_result(payload)

        task.asyncio_task = asyncio.create_task(_finish())
        return task

    dispatcher.dispatch.side_effect = _dispatch
    dispatcher.calls = calls
    return dispatcher


async def _drive_workflow(
    store: dict[str, str],
    by_label: dict[str, Any],
    *,
    default: Any,
    journal_source: str | None = None,
    progress_path: str | None = None,
) -> tuple[Any, WorkflowDriver, Any, Any]:
    """Run the shipped initial-coverage script through the real engine with
    the real driver as host; children are answered by ``by_label``."""
    from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
        WorkflowHost,
        WorkflowLimits,
        run_workflow_script,
    )
    from ptc_agent.agent.middleware.background_subagent.workflow.prebuilt import (
        read_assembled_workflow_file,
    )

    registry = RecordingRegistry()
    run_task = await registry.register(
        tool_call_id="workflow-run",
        description="chain test",
        prompt="script",
        subagent_type="workflow",
        run_id="launch-1",
    )
    backend = make_fs_backend(store)
    script = read_assembled_workflow_file(
        REPO_ROOT / "workflows" / "initial-coverage" / "workflow.js"
    )
    dispatcher = make_label_dispatcher(registry, backend, by_label, default=default)
    spec = WorkflowRunSpec(
        run_task=run_task,
        registry=registry,
        dispatcher=dispatcher,
        backend=backend,
        thread_id="thread-1",
        short_thread_id="short-1",
        script=script,
        meta=compile_check(script),
        source="inline",
        caps=_caps(),
        journal_source=journal_source,
        progress_path=progress_path,
    )
    from src.dalton.workflows.modeling_lock import bind_script_run_context

    driver = WorkflowDriver(spec)
    driver._sem = asyncio.Semaphore(8)
    prior_review_rounds = await driver._journal.ensure_review_rounds_loaded()
    prior_result = await driver._journal.load_prior_result()
    prior_draft_reviews = await driver._journal.load_prior_draft_reviews()
    spec_host = create_autospec(WorkflowHost, instance=True)
    spec_host.agent.side_effect = driver.agent
    spec_host.phase.side_effect = driver.phase
    spec_host.log.side_effect = driver.log
    script_args = bind_script_run_context(
        {
            "ticker": "META",
            "company": "Meta",
            "workspace_dir": ".",
            "as_of": "2026-10-23",
        },
        run_id=driver.wf_task_id,
        run_dir=driver.base_rel,
        resumed_from=journal_source,
        prior_review_rounds=prior_review_rounds,
        prior_result=prior_result,
        prior_draft_reviews=prior_draft_reviews,
    )
    outcome = await run_workflow_script(
        script,
        script_args,
        spec_host,
        WorkflowLimits(memory_limit_mb=64, cpu_budget_s=60.0),
    )
    if outcome.status == "completed":
        await driver._write_json("result.json", outcome.result)
    return outcome, driver, dispatcher, backend


def _journal_entry_of(backend: Any, driver: WorkflowDriver, label: str) -> dict[str, Any]:
    doc = json.loads(
        backend.writes[f".agents/threads/short-1/workflows/{driver.wf_task_id}/journal/{label}.json"]
    )
    return doc["dispatches"][-1]


@pytest.mark.asyncio
async def test_real_script_block_fill_resume_chain() -> None:
    """Four steps against the real workflow.js, journal and driver:

    1. the valuation fetch branch answers ok with EMPTY files → the workflow
       blocks before the draft;
    2. the main thread fills valuation-data.json;
    3. the same params with resume re-dispatch exactly the failed branch —
       its re-run writes NEW content (v2), different from the manual fill;
    4. the write stage downstream reads the RE-DISPATCHED content — it parses
       its input path off the prompt the workflow sends and reads that file
       through the run's backend, quoting what it actually read (a wrong
       path in the prompt fails the chain), never the manual fill.
    """
    store: dict[str, str] = {}
    bg_path = "./drafts/2026-10-23-background.md"
    ind_path = "./research/2026-10-23-ic/industry.md"
    lens_json = "./research/2026-10-23-ic/lenses.json"
    lens_md = "./drafts/2026-10-23-lenses.md"
    data_path = "./research/2026-10-23-ic/valuation-data.json"

    # Step 1: healthy branches write their deliverables; the fetch branch is
    # the timed-out shape — ok with no files.
    outcome1, driver1, dispatcher1, backend1 = await _drive_workflow(
        store,
        {
            "公司背景": Writes(
                _ok({"files": [bg_path], "summary": "背景 v1"}),
                {bg_path: "背景产物 v1"},
            ),
            "行业支线": Writes(
                _ok({"files": [ind_path], "summary": "行业 v1"}),
                {ind_path: "行业产物 v1"},
            ),
            "财务镜头": Writes(
                _ok({"files": [lens_json, lens_md], "summary": "镜头 v1"}),
                {lens_json: json.dumps({"lenses": [1, 2, 3]}), lens_md: "镜头产物 v1"},
            ),
            "估值取数": Immediate(_ok({"files": [], "summary": "未落盘，本轮超时"})),
            "支线核验": _probe_answer,
        },
        default=_generic_writes,
    )
    assert outcome1.status == "completed", outcome1.error
    result1 = outcome1.result
    assert result1["ok"] is False
    assert result1["missing"] == ["val"]
    assert "估值历史与可比" in result1["blocked"]
    dispatched1 = {str(c["description"]) for c in dispatcher1.calls}
    assert "估值历史与可比" not in dispatched1, "no write stage off an empty fetch"
    assert "初筛成稿" not in dispatched1
    fetch1 = _journal_entry_of(backend1, driver1, "估值取数")
    assert fetch1["status"] == "partial" and fetch1["replayable"] is False

    # Step 2: the main thread fills the data file in the workspace (run 1's
    # store — make_fs_backend copies its argument, so the fill goes here).
    backend1.writes[data_path] = "主线程手填的取数稿（等待重派覆盖）"

    # Step 3: same params + resume. The healthy branches replay from run 1's
    # journal; only the failed fetch re-dispatches, writing v2 content.
    source1 = f".agents/threads/short-1/workflows/{driver1.wf_task_id}"
    v2_data = "重派取数稿 v2：ln(P1/P0)=ln(EPS1/EPS0)+ln(PE1/PE0) 分解原始数据"
    valuation_v2 = "估值成稿 v2（基于重派取数）：\n" + "ln(P1/P0) 分解与可比表行\n" * 40
    comps_v2 = "x" * 1200
    store2 = dict(backend1.writes)  # run 1's files + journals, incl. the fill
    store2["./research/2026-10-23-ic/underwriting-summary.md"] = (
        "已保存 thesis 版本 1\n赔率计算摘要（立场：中性）\n"
    )
    store2["./research/2026-10-23-ic/questions.md"] = "12 问初筛底稿\n"
    store2["./drafts/2026-10-23-initial-coverage.md"] = "# 初筛\n\n## 摘要\n摘要。\n"

    async def _write_stage(prompt: str, backend: Any) -> Writes:
        """The write child: take the input path the workflow's PROMPT names
        (“以 <path> 为底”), read that file through the run's own backend, and
        quote what was actually read — a wrong path in the prompt fails here."""
        match = re.search(r"以 (\S+) 为底", prompt)
        assert match, "the write prompt must name its input data file"
        source_file = match.group(1)
        data_text = await backend.aread_text(source_file)
        assert data_text is not None, f"write stage input {source_file!r} not on disk"
        return Writes(
            _ok(
                {
                    "files": [
                        "./research/2026-10-23-ic/valuation.md",
                        "./research/2026-10-23-ic/comps.xlsx",
                    ],
                    "summary": f"写稿基于取数稿：{data_text}",
                }
            ),
            {
                "./research/2026-10-23-ic/valuation.md": valuation_v2,
                "./research/2026-10-23-ic/comps.xlsx": comps_v2,
            },
        )

    outcome2, driver2, dispatcher2, backend2 = await _drive_workflow(
        store2,
        {
            "估值取数": Writes(
                _ok({"files": [data_path], "summary": "重派取数完成 v2"}),
                {data_path: v2_data},
            ),
            "支线核验": _probe_answer,
            "估值历史与可比": _write_stage,
            "草稿探测": Immediate(
                _ok(
                    {
                        "files": ["./drafts/2026-10-23-initial-coverage.md"],
                        "draft_content": "absent",
                    }
                )
            ),
            "赔率摘要核验": Immediate(
                _ok(
                    {
                        "files": ["./research/2026-10-23-ic/underwriting-summary.md"],
                        "exists": True,
                        "first_line": "已保存 thesis 版本 1",
                    }
                )
            ),
            "审稿": Immediate(
                _ok(
                    {
                        "files": [
                            "./drafts/2026-10-23-initial-coverage.md",
                            "./research/2026-10-23-ic/questions.md",
                            "./research/2026-10-23-ic/underwriting-summary.md",
                        ],
                        "verdict": "block",
                        "summary": "测试收尾 block",
                        "must_fix": [],
                        "draft_sha256": "a" * 64,
                        # 审稿契约（提示词第 1 批 #2）：items 逐项覆盖 1–9，
                        # 缺项的结果按审稿失败处理而不是 block。
                        "items": [
                            {"check": n, "result": "revise", "reason": "block 用例"}
                            for n in range(1, 10)
                        ],
                    }
                )
            ),
        },
        default=_generic_writes,
        journal_source=source1,
    )
    assert outcome2.status == "completed", outcome2.error
    assert outcome2.result["ok"] is False
    assert outcome2.result["blocked"] == "测试收尾 block"
    assert any(item.startswith("审稿 block") for item in outcome2.result["incomplete"])

    dispatched2 = [str(c["description"]) for c in dispatcher2.calls]
    assert "估值取数" in dispatched2, "the failed branch re-dispatches"
    for healthy in ("公司背景", "行业支线", "财务镜头"):
        assert healthy not in dispatched2, f"{healthy} must replay, not re-dispatch"
    assert "估值历史与可比" in dispatched2, "the write stage runs off the re-dispatched data"

    # Step 4: the write stage READ the re-dispatched content — its journaled
    # answer quotes v2, never the main thread's manual fill.
    write_entry = _journal_entry_of(backend2, driver2, "估值历史与可比")
    assert "重派取数稿 v2" in write_entry["result"]["summary"]
    assert "手填" not in write_entry["result"]["summary"]
    assert backend2.writes[data_path] == v2_data, "the re-dispatch overwrote the manual fill"
    assert write_entry["artifacts"] == [
        {
            "path": "./research/2026-10-23-ic/valuation.md",
            "sha256": hashlib.sha256(valuation_v2.encode("utf-8")).hexdigest(),
        },
        {
            "path": "./research/2026-10-23-ic/comps.xlsx",
            "sha256": hashlib.sha256(comps_v2.encode("utf-8")).hexdigest(),
        },
    ]
    # And the replayed healthy branches carry their origin, unchanged.
    replayed = _journal_entry_of(backend2, driver2, "公司背景")
    assert replayed["resumed_from"] == source1


@pytest.mark.asyncio
async def test_initial_coverage_underwriting_summary_pause_and_resume_through_real_journal() -> None:
    """Round 4 #2: when underwriting-summary.md is absent on Run 1, 赔率摘要核验
    still declares `files: [underwritingSummaryPath]`, so WorkflowJournal records
    `replayable: False`. After the main agent writes underwriting-summary.md and
    resumes with `journal_source=source1`, 赔率摘要核验 is NOT replayed from the
    stale 'exists: False' entry — it re-dispatches, reads the newly written summary,
    and the workflow proceeds to 初筛成稿 and 审稿 while replaying earlier branches."""
    uw_path = "./research/2026-10-23-ic/underwriting-summary.md"
    q_path = "./research/2026-10-23-ic/questions.md"
    draft_path = "./drafts/2026-10-23-initial-coverage.md"
    proposal_path = "./research/2026-10-23-ic/knowledge-proposal.json"

    def _draft_probe(_prompt: str, backend: Any) -> Immediate:
        content = backend.files.get(draft_path, "absent")
        return Immediate(_ok({"files": [draft_path], "draft_content": content}))

    def _uw_probe(_prompt: str, backend: Any) -> Immediate:
        if uw_path in backend.files:
            first_line = backend.files[uw_path].splitlines()[0]
            return Immediate(
                _ok({"files": [uw_path], "exists": True, "first_line": first_line})
            )
        return Immediate(
            _ok({"files": [uw_path], "exists": False, "first_line": "none"})
        )

    store1: dict[str, str] = {}
    by_label = {
        "支线核验": _probe_answer,
        "草稿探测": _draft_probe,
        "知识层草案": Writes(
            _ok({"files": [proposal_path], "summary": "知识层草案 v1"}),
            {proposal_path: json.dumps({"thesis": [{"op": "create", "value": {}}]})},
        ),
        "赔率摘要核验": _uw_probe,
        "初筛成稿": Writes(
            _ok(
                {
                    "files": [draft_path, uw_path],
                    "summary": "成稿完成",
                    "sha256": "a" * 64,
                    "underwriting_version": 1,
                }
            ),
            {
                draft_path: "# 初筛\n\n## 摘要\n摘要。\n",
                q_path: "# 12 问初筛\n## Q1. 问题\n",
            },
        ),
        "语言审查 1": Writes(
            _ok({"files": [draft_path], "summary": "语言审查 1", "sha256": "a" * 64}),
            {draft_path: "# 初筛\n\n## 摘要\n摘要。\n"},
        ),
        "审稿": Immediate(
            _ok(
                {
                    "files": [draft_path, q_path, uw_path],
                    "verdict": "block",
                    "summary": "进到审稿即止",
                    "must_fix": [],
                    "draft_sha256": "a" * 64,
                    "items": [
                        {"check": n, "result": "revise", "reason": "ok"}
                        for n in range(1, 10)
                    ],
                }
            )
        ),
    }

    # Run 1: underwriting-summary.md does not exist -> pauses before 初筛成稿
    outcome1, driver1, dispatcher1, backend1 = await _drive_workflow(
        store1,
        by_label,
        default=_generic_writes,
    )
    assert outcome1.status == "completed", outcome1.error
    assert outcome1.result["ok"] is False
    assert "已保存 thesis 版本 N" in outcome1.result["blocked"]
    dispatched1 = [str(c["description"]) for c in dispatcher1.calls]
    assert "赔率摘要核验" in dispatched1
    assert "初筛成稿" not in dispatched1

    uw_entry1 = _journal_entry_of(backend1, driver1, "赔率摘要核验")
    assert uw_entry1["result"]["exists"] is False
    assert uw_entry1["replayable"] is False, (
        "a probe of a non-existent file must declare the path in `files` so the journal marks it non-replayable"
    )

    # Main agent formally saves thesis and writes underwriting-summary.md on disk
    backend1.writes[uw_path] = (
        "已保存 thesis 版本 1\n"
        "赔率计算摘要（立场：中性，期限：18 个月）：\n"
        "- 三情景价格区间：悲观 75–85 / 基准 95–105 / 乐观 120–130\n"
    )
    source1 = f".agents/threads/short-1/workflows/{driver1.wf_task_id}"
    store2 = dict(backend1.writes)

    # Run 2: resume with same params and journal_source=source1
    outcome2, driver2, dispatcher2, backend2 = await _drive_workflow(
        store2,
        by_label,
        default=_generic_writes,
        journal_source=source1,
    )
    assert outcome2.status == "completed", outcome2.error
    assert outcome2.result["blocked"] == "进到审稿即止"

    dispatched2 = [str(c["description"]) for c in dispatcher2.calls]
    for replayed_label in ("公司背景", "行业支线", "财务镜头", "估值取数", "估值历史与可比", "bull/bear 快速版", "知识层草案"):
        assert replayed_label not in dispatched2, f"{replayed_label} must replay from Run 1's journal"
    assert "赔率摘要核验" in dispatched2, "赔率摘要核验 must re-dispatch after underwriting-summary.md is created"
    assert "初筛成稿" in dispatched2, "resumed run must proceed past the pause point to 初筛成稿"
    assert "审稿" in dispatched2, "resumed run must reach 审稿"

    uw_entry2 = _journal_entry_of(backend2, driver2, "赔率摘要核验")
    assert uw_entry2["result"]["exists"] is True
    assert uw_entry2["replayable"] is True
    assert uw_entry2["artifacts"] == [
        {
            "path": uw_path,
            "sha256": hashlib.sha256(store2[uw_path].encode("utf-8")).hexdigest(),
        }
    ]


@pytest.mark.asyncio
async def test_initial_coverage_e2e_pause_reunderwrite_resume_and_check_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 6 #1/#2/#3/#4: end-to-end test using the real WorkflowDriver, WorkflowJournal,
    and run_check_done covering:
    首次暂停(100) -> 暂停期间主 agent 正式写入依赖文档与 thesis v1(150) 并按固定格式写摘要 ->
    resume -> 成稿(v1) -> 语言审查 1 改动草稿 -> 审稿 -> 修订 1(声明摘要文件, needs_reunderwrite=true, v1) 立刻停 ->
    主 agent 写入 thesis v2 并更新摘要 -> resume(200) -> 成稿与修订重跑(v2) -> 复审 -> 赔率摘要复核(三者一致=2) ->
    终稿审稿 -> 调用完成检查（沿 resume.json 回溯到 100，按 since 过滤依赖文档通过，三者版本号一致=2）."""
    from tests.unit.dalton.test_check_done import (
        DEFAULT_IC_DRAFT,
        DEFAULT_IC_PROPOSAL,
        DEFAULT_IC_QUESTIONS,
        IC_DOCS,
        PARAMS,
        WS,
        _make_backend,
        _patch_knowledge,
        _patch_verdicts,
        _verdict_row,
        _with_full_language_sidecars,
    )
    from src.dalton.tools.check_done_tools import run_check_done

    bg_path = "./drafts/2026-10-23-background.md"
    ind_path = "./research/2026-10-23-ic/industry.md"
    lens_json = "./research/2026-10-23-ic/lenses.json"
    lens_md = "./drafts/2026-10-23-lenses.md"
    val_data = "./research/2026-10-23-ic/valuation-data.json"
    val_md = "./research/2026-10-23-ic/valuation.md"
    comps_xlsx = "./research/2026-10-23-ic/comps.xlsx"
    bb_path = "./research/2026-10-23-ic/bullbear-quick.md"
    q_path = "./research/2026-10-23-ic/questions.md"
    proposal_path = "./research/2026-10-23-ic/knowledge-proposal.json"
    uw_path = "./research/2026-10-23-ic/underwriting-summary.md"
    draft_path = "./drafts/2026-10-23-initial-coverage.md"

    draft_v1_raw = DEFAULT_IC_DRAFT + "\n乐观情景退出倍数 32x（初稿）。\n"
    draft_v1_raw_sha = hashlib.sha256(draft_v1_raw.encode("utf-8")).hexdigest()
    draft_v1 = DEFAULT_IC_DRAFT + "\n乐观情景退出倍数 32x。\n"
    draft_v1_sha = hashlib.sha256(draft_v1.encode("utf-8")).hexdigest()
    draft_v2_raw = DEFAULT_IC_DRAFT + "\n乐观情景退出倍数 28x（重跑初稿）。\n"
    draft_v2_raw_sha = hashlib.sha256(draft_v2_raw.encode("utf-8")).hexdigest()
    draft_v2 = DEFAULT_IC_DRAFT + "\n乐观情景退出倍数 28x。\n"
    draft_v2_sha = hashlib.sha256(draft_v2.encode("utf-8")).hexdigest()

    def _current_uw_version(backend: Any) -> int:
        first_line = backend.files.get(uw_path, "").splitlines()[0]
        return 2 if "版本 2" in first_line else 1

    def _draft_probe(_prompt: str, backend: Any) -> Immediate:
        content = backend.files.get(draft_path, "absent")
        return Immediate(_ok({"files": [draft_path], "draft_content": content}))

    def _uw_probe(_prompt: str, backend: Any) -> Immediate:
        if uw_path in backend.files:
            first_line = backend.files[uw_path].splitlines()[0]
            return Immediate(
                _ok({"files": [uw_path], "exists": True, "first_line": first_line})
            )
        return Immediate(
            _ok({"files": [uw_path], "exists": False, "first_line": "none"})
        )

    def _uw_recheck(_prompt: str, backend: Any) -> Immediate:
        first_line = backend.files[uw_path].splitlines()[0]
        return Immediate(
            _ok(
                {
                    "files": [uw_path, draft_path],
                    "exists": True,
                    "first_line": first_line,
                }
            )
        )

    def _draft_writer(_prompt: str, backend: Any) -> Writes:
        ver = _current_uw_version(backend)
        if ver == 1:
            return Writes(
                _ok(
                    {
                        "files": [draft_path, q_path, uw_path],
                        "summary": "成稿 v1",
                        "sha256": draft_v1_raw_sha,
                        "underwriting_version": 1,
                    }
                ),
                {draft_path: draft_v1_raw, q_path: DEFAULT_IC_QUESTIONS},
            )
        return Writes(
            _ok(
                {
                    "files": [draft_path, q_path, uw_path],
                    "summary": "成稿 v2（按新摘要重跑）",
                    "sha256": draft_v2_raw_sha,
                    "underwriting_version": 2,
                }
            ),
            {draft_path: draft_v2_raw, q_path: DEFAULT_IC_QUESTIONS},
        )

    def _lang1_writer(_prompt: str, backend: Any) -> Writes:
        # 语言审查 1 modifies draft_path on disk so that on resume after Pause 2,
        # 初筛成稿's prior journal output no longer matches disk and 初筛成稿 re-runs.
        ver = _current_uw_version(backend)
        body = draft_v1 if ver == 1 else draft_v2
        sha = draft_v1_sha if ver == 1 else draft_v2_sha
        return Writes(
            _ok({"files": [draft_path], "summary": "语言审查 1", "sha256": sha}),
            {draft_path: body},
        )

    def _revision1_writer(_prompt: str, backend: Any) -> Writes:
        ver = _current_uw_version(backend)
        if ver == 1:
            return Writes(
                _ok(
                    {
                        "files": [draft_path, q_path, uw_path],
                        "summary": "发现需要修改乐观情景倍数，等待主智能体重写赔率",
                        "sha256": draft_v1_sha,
                        "needs_reunderwrite": True,
                        "underwriting_version": 1,
                    }
                ),
                {draft_path: draft_v1, q_path: DEFAULT_IC_QUESTIONS},
            )
        return Writes(
            _ok(
                {
                    "files": [draft_path, q_path, uw_path],
                    "summary": "已按版本 2 赔率摘要将乐观情景倍数更新为 28x",
                    "sha256": draft_v2_sha,
                    "needs_reunderwrite": False,
                    "underwriting_version": 2,
                }
            ),
            {draft_path: draft_v2, q_path: DEFAULT_IC_QUESTIONS},
        )

    def _evidence_probe(prompt: str, backend: Any) -> Immediate:
        paths = [
            line[2:].strip()
            for line in prompt.splitlines()
            if line.startswith("- ") and "|" not in line
        ]
        entries = []
        for p in paths:
            content = backend.files.get(p, "")
            sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
            entries.append(f"{p}|{sha}")
        return Immediate(_ok({"files": entries}))

    by_label = {
        "公司背景": Writes(
            _ok({"files": [bg_path], "summary": "公司背景"}),
            {bg_path: "背景" * 200},
        ),
        "行业支线": Writes(
            _ok({"files": [ind_path], "summary": "行业支线"}),
            {ind_path: "行业" * 200},
        ),
        "财务镜头": Writes(
            _ok({"files": [lens_json, lens_md], "summary": "财务镜头"}),
            {
                lens_json: json.dumps({"lenses": ["l" * 20] * 3}),
                lens_md: "镜头" * 200,
            },
        ),
        "估值取数": Writes(
            _ok({"files": [val_data], "summary": "估值取数"}),
            {val_data: json.dumps({"pe": 15})},
        ),
        "支线核验": _probe_answer,
        "估值历史与可比": Writes(
            _ok({"files": [val_md, comps_xlsx], "summary": "估值历史与可比"}),
            {val_md: "估值" * 200, comps_xlsx: "x" * 1200},
        ),
        "bull/bear 快速版": Writes(
            _ok({"files": [bb_path], "summary": "bull/bear"}),
            {bb_path: "多空" * 200},
        ),
        "草稿探测": _draft_probe,
        "知识层草案": Writes(
            _ok({"files": [proposal_path], "summary": "知识层草案"}),
            {proposal_path: DEFAULT_IC_PROPOSAL},
        ),
        "赔率摘要核验": _uw_probe,
        "初筛成稿": _draft_writer,
        "语言审查 1": _lang1_writer,
        "审稿": Immediate(
            _ok(
                {
                    "files": [draft_path, q_path, uw_path],
                    "verdict": "revise",
                    "summary": "乐观情景倍数偏高，需下调至 28x",
                    "must_fix": ["将乐观情景倍数从 32x 下调至 28x"],
                    "items": [
                        {"check": n, "result": "revise" if n == 5 else "pass", "reason": "ok"}
                        for n in range(1, 10)
                    ],
                }
            )
        ),
        "修订 1": _revision1_writer,
        "赔率摘要复核": _uw_recheck,
        "复审 1": Immediate(
            _ok(
                {
                    "files": [draft_path, q_path, uw_path],
                    "verdict": "pass",
                    "summary": "已按版本 2 赔率摘要修正",
                    "must_fix": [],
                    "items": [
                        {"check": n, "result": "pass", "reason": "ok"}
                        for n in range(1, 10)
                    ],
                }
            )
        ),
        "笔记语言审查": Writes(
            _ok(
                {
                    "files": [bg_path, lens_md, ind_path, val_md, bb_path, q_path],
                    "summary": "笔记语言审查通过",
                }
            ),
            {},
        ),
        "语言审查 2": Writes(
            _ok({"files": [draft_path], "summary": "语言审查 2", "sha256": draft_v2_sha}),
            {draft_path: draft_v2},
        ),
        "终稿审稿": Immediate(
            _ok(
                {
                    "files": [draft_path, q_path, uw_path],
                    "verdict": "pass",
                    "summary": "终稿审稿通过",
                    "must_fix": [],
                    "items": [
                        {"check": n, "result": "pass", "reason": "ok"}
                        for n in range(1, 10)
                    ],
                }
            )
        ),
        "产物核验": _evidence_probe,
    }

    def _pin_dispatch_timestamps(store: dict[str, str], run_dir: str, ts: float) -> None:
        prefix = f"{run_dir}/journal/"
        for k, v in list(store.items()):
            clean = k[2:] if k.startswith("./") else k
            if clean.startswith(prefix) and clean.endswith(".json"):
                doc = json.loads(v)
                for entry in doc.get("dispatches") or []:
                    if isinstance(entry, dict):
                        entry["recorded_at"] = ts
                store[k] = json.dumps(doc)

    progress_path = "./research/2026-10-23-ic/.progress.json"

    # 1) Run 1 (started at 100.0): pauses at 赔率摘要核验 before 初筛成稿
    outcome1, driver1, dispatcher1, backend1 = await _drive_workflow(
        {},
        by_label,
        default=_generic_writes,
        progress_path=progress_path,
    )
    assert outcome1.status == "completed", outcome1.error
    assert outcome1.result["ok"] is False
    assert "已保存 thesis 版本 N" in outcome1.result["blocked"]
    assert "初筛成稿" not in [str(c["description"]) for c in dispatcher1.calls]

    source1 = f".agents/threads/short-1/workflows/{driver1.wf_task_id}"
    _pin_dispatch_timestamps(backend1.writes, source1, 100.0)
    backend1.writes[f"{source1}/status.json"] = json.dumps(
        {
            "run_id": driver1.wf_task_id,
            "name": "initial-coverage",
            "status": "completed",
            "updated_at": 110.0,
        }
    )

    # 2) Pause 1 (at 150.0): main agent formally writes agenda/debate/company/drivers/management + thesis v1,
    #    and writes underwriting-summary.md with fixed header "已保存 thesis 版本 1"
    backend1.writes[uw_path] = (
        "已保存 thesis 版本 1\n"
        "赔率计算摘要（立场：中性，期限：18 个月）：\n"
        "- 三情景价格区间：悲观 75–85 / 基准 95–105 / 乐观 125–135\n"
    )
    store2 = dict(backend1.writes)

    # 3) Run 2 (resume=run1, started at 180.0): runs 初筛成稿 -> 语言审查 1 (modifies draft) ->
    #    审稿 (revise) -> 修订 1 (needs_reunderwrite=true) -> pauses immediately before 复审 1
    outcome2, driver2, dispatcher2, backend2 = await _drive_workflow(
        store2,
        by_label,
        default=_generic_writes,
        journal_source=source1,
        progress_path=progress_path,
    )
    assert outcome2.status == "completed", outcome2.error
    assert outcome2.result["ok"] is False
    assert outcome2.result["needs_reunderwrite"] is True
    assert "needs_reunderwrite=true" in outcome2.result["blocked"]
    dispatched2 = [str(c["description"]) for c in dispatcher2.calls]
    assert "初筛成稿" in dispatched2
    assert "语言审查 1" in dispatched2
    assert "审稿" in dispatched2
    assert "修订 1" in dispatched2
    assert "复审 1" not in dispatched2, "must pause before 复审 1 when needs_reunderwrite is true"

    # Record resume.json in Run 2's directory (as create_run_workflow_tool does)
    source2 = f".agents/threads/short-1/workflows/{driver2.wf_task_id}"
    _pin_dispatch_timestamps(backend2.writes, source2, 180.0)
    backend2.writes[f"{source2}/resume.json"] = json.dumps(
        {"resumed_from": source1, "claimed_by": driver2.wf_task_id, "claimed_at": 180.0}
    )
    backend2.writes[f"{source2}/status.json"] = json.dumps(
        {
            "run_id": driver2.wf_task_id,
            "name": "initial-coverage",
            "status": "completed",
            "updated_at": 190.0,
        }
    )

    # 4) Pause 2: main agent formally writes thesis version 2 and updates underwriting-summary.md
    backend2.writes[uw_path] = (
        "已保存 thesis 版本 2\n"
        "赔率计算摘要（立场：中性，期限：18 个月）：\n"
        "- 三情景价格区间：悲观 75–85 / 基准 95–105 / 乐观 115–125\n"
    )
    store3 = dict(backend2.writes)

    # 5) Run 3 (resume=run2, started at 200.0): resuming from Run 2's needs_reunderwrite=true
    #    pause reuses the existing draft directly and skips 初筛成稿 / 语言审查 1 / 审稿;
    #    only 赔率摘要核验, 修订 1 (v2), 复审 1, 笔记语言审查, 语言审查 2, 赔率摘要复核 run.
    outcome3, driver3, dispatcher3, backend3 = await _drive_workflow(
        store3,
        by_label,
        default=_generic_writes,
        journal_source=source2,
        progress_path=progress_path,
    )
    assert outcome3.status == "completed", outcome3.error
    assert outcome3.result["ok"] is True, outcome3.result["incomplete"]
    dispatched3 = [str(c["description"]) for c in dispatcher3.calls]
    for cached in (
        "公司背景",
        "行业支线",
        "财务镜头",
        "估值取数",
        "估值历史与可比",
        "bull/bear 快速版",
        "知识层草案",
        "初筛成稿",
        "语言审查 1",
        "审稿",
    ):
        assert cached not in dispatched3, f"{cached} must hit cache on reunderwrite resume"
    assert "赔率摘要核验" in dispatched3
    assert "修订 1" in dispatched3
    assert "复审 1" in dispatched3
    assert "赔率摘要复核" in dispatched3
    # 语言审查 2 did not change draft_v2_sha, so no redundant 终稿审稿 dispatch
    assert "终稿审稿" not in dispatched3
    assert outcome3.result["review_rounds"] == 2

    source3 = f".agents/threads/short-1/workflows/{driver3.wf_task_id}"
    _pin_dispatch_timestamps(backend3.writes, source3, 200.0)
    backend3.writes[f"{source3}/resume.json"] = json.dumps(
        {"resumed_from": source2, "claimed_by": driver3.wf_task_id, "claimed_at": 200.0}
    )
    backend3.writes[f"{source3}/status.json"] = json.dumps(
        {
            "run_id": driver3.wf_task_id,
            "name": "initial-coverage",
            "status": "completed",
            "updated_at": 210.0,
        }
    )

    # 6) Call run_check_done against the final workspace state and DB version 2.
    #    All dependency docs were written during Pause 1 at 150.0 (between Run 1 at 100.0 and Run 3 at 200.0).
    check_files: dict[str, str] = {}
    for k, v in backend3.writes.items():
        clean_key = k[2:] if k.startswith("./") else k
        check_files[clean_key] = v
    check_files["drafts/2026-10-23-initial-coverage.audit.md"] = (
        "# 数字核验报告\n- **草稿哈希**：`" + draft_v2_sha[:16] + "…`\n"
    )
    _with_full_language_sidecars(check_files)

    _patch_knowledge(
        monkeypatch,
        IC_DOCS,
        start_epochs={driver3.wf_task_id: 200},
        thread_start_epoch=100,
        thesis_version_no=2,
        doc_timestamps={doc: 150.0 for doc in IC_DOCS},
    )
    _patch_verdicts(
        monkeypatch,
        [_verdict_row("NEW_THESIS", run_id=driver3.wf_task_id)],
    )

    done_res = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(check_files),
        workspace_id=WS,
        run_id=driver3.wf_task_id,
        thread_id="short-1",
    )
    assert done_res["done"] is True, done_res["missing"]
    assert done_res["missing"] == []


@pytest.mark.asyncio
async def test_superseded_artifacts_stay_cached_across_two_hop_resume() -> None:
    """When a later ok dispatch (e.g. 笔记语言审查) edits a branch file in Run 1,
    replaying the branch in Run 2 refreshes its recorded artifact hash to the
    superseded disk digest so Run 3 (resuming from Run 2 even if Run 2 stopped
    before 笔记语言审查) still hits cache on the branch."""
    prompt = "write branch note"
    digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    orig_sha = hashlib.sha256(b"v1 branch content").hexdigest()
    polished_body = "v2 language-polished branch content"
    polished_sha = hashlib.sha256(polished_body.encode("utf-8")).hexdigest()

    run1 = ".agents/threads/short-1/workflows/run-1"
    run2 = ".agents/threads/short-1/workflows/run-2"
    run3 = ".agents/threads/short-1/workflows/run-3"
    backend = make_fs_backend(
        {
            "./drafts/2026-10-23-background.md": polished_body,
            f"{run1}/journal/公司背景.json": json.dumps(
                {
                    "label": "公司背景",
                    "dispatches": [
                        {
                            "seq": 1,
                            "label": "公司背景",
                            "prompt_sha256": digest,
                            "status": "ok",
                            "result": {"files": ["./drafts/2026-10-23-background.md"]},
                            "result_kind": "parsed",
                            "artifacts": [
                                {"path": "./drafts/2026-10-23-background.md", "sha256": orig_sha}
                            ],
                            "replayable": True,
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            # 笔记语言审查 lists path without leading './' and updates the file on disk.
            f"{run1}/journal/笔记语言审查.json": json.dumps(
                {
                    "label": "笔记语言审查",
                    "dispatches": [
                        {
                            "seq": 15,
                            "label": "笔记语言审查",
                            "prompt_sha256": "f" * 64,
                            "status": "ok",
                            "result": {"files": ["drafts/2026-10-23-background.md"]},
                            "result_kind": "parsed",
                            "artifacts": [
                                {"path": "drafts/2026-10-23-background.md", "sha256": polished_sha}
                            ],
                            "replayable": True,
                        }
                    ],
                },
                ensure_ascii=False,
            ),
        }
    )

    j2 = WorkflowJournal(
        backend,
        base_rel=run2,
        run_id="run-2",
        workflow="initial-coverage",
        journal_source=run1,
    )
    replayed_2 = await j2.find_replayable("公司背景", prompt)
    assert replayed_2 is not None, "normalized path match must recognize superseded artifact"
    assert replayed_2["artifacts"] == [
        {"path": "./drafts/2026-10-23-background.md", "sha256": polished_sha}
    ]
    await j2.record_replay(replayed_2, seq=1, label="公司背景", phase="取证")

    # Run 2 stopped before 笔记语言审查; Run 3 resumes from Run 2 and must still hit cache.
    j3 = WorkflowJournal(
        backend,
        base_rel=run3,
        run_id="run-3",
        workflow="initial-coverage",
        journal_source=run2,
    )
    replayed_3 = await j3.find_replayable("公司背景", prompt)
    assert replayed_3 is not None, "two-hop resume must keep superseded branch cached"


@pytest.mark.asyncio
async def test_cross_resume_review_rounds_persisted_in_progress_and_caps_at_three() -> None:
    """Cumulative review_rounds persists in .progress.json & status.json across resumes:
    - Run 1: 审稿(1, revise) -> 修订 1(needs_reunderwrite=true) -> pauses (review_rounds=1)
    - Run 2 (resume=run1, v2 summary): replays 审稿(stays 1), runs 修订 1 -> 复审 1(2, revise) ->
      in-run 修订 2(needs_reunderwrite=true) -> pauses (review_rounds=2)
    - Run 3 (resume=run2, v3 summary): reads back review_rounds=2 from .progress.json,
      replays 审稿/修订 1/复审 1, runs 修订 2 -> 复审 2(3, still revise) ->
      writes review-open-items.md and ends with PM handoff (do_not_resume=True)."""
    from tests.unit.dalton.test_check_done import (
        DEFAULT_IC_DRAFT,
        DEFAULT_IC_PROPOSAL,
        DEFAULT_IC_QUESTIONS,
    )

    bg_path = "./drafts/2026-10-23-background.md"
    ind_path = "./research/2026-10-23-ic/industry.md"
    lens_json = "./research/2026-10-23-ic/lenses.json"
    lens_md = "./drafts/2026-10-23-lenses.md"
    val_data = "./research/2026-10-23-ic/valuation-data.json"
    val_md = "./research/2026-10-23-ic/valuation.md"
    comps_xlsx = "./research/2026-10-23-ic/comps.xlsx"
    bb_path = "./research/2026-10-23-ic/bullbear-quick.md"
    q_path = "./research/2026-10-23-ic/questions.md"
    proposal_path = "./research/2026-10-23-ic/knowledge-proposal.json"
    uw_path = "./research/2026-10-23-ic/underwriting-summary.md"
    draft_path = "./drafts/2026-10-23-initial-coverage.md"
    progress_path = "./research/2026-10-23-ic/.progress.json"
    open_items_path = "./research/2026-10-23-ic/review-open-items.md"

    draft_v1 = DEFAULT_IC_DRAFT + "\nv1\n"
    draft_v1_sha = hashlib.sha256(draft_v1.encode("utf-8")).hexdigest()
    draft_v2 = DEFAULT_IC_DRAFT + "\nv2\n"
    draft_v2_sha = hashlib.sha256(draft_v2.encode("utf-8")).hexdigest()
    draft_v3 = DEFAULT_IC_DRAFT + "\nv3\n"
    draft_v3_sha = hashlib.sha256(draft_v3.encode("utf-8")).hexdigest()

    def _uw_ver(backend: Any) -> int:
        first_line = backend.files.get(uw_path, "").splitlines()[0]
        if "版本 3" in first_line:
            return 3
        if "版本 2" in first_line:
            return 2
        return 1

    def _probe_answer(prompt: str, _backend: Any) -> Immediate:
        paths = [
            line[2:].split("（")[0].strip()
            for line in prompt.splitlines()
            if line.startswith("- ") and "|" not in line
        ]
        return Immediate(_ok({"files": [f"{p}|ok" for p in paths]}))

    def _draft_probe(_prompt: str, backend: Any) -> Immediate:
        return Immediate(
            _ok({"files": [draft_path], "draft_content": backend.files.get(draft_path, "absent")})
        )

    def _uw_probe(_prompt: str, backend: Any) -> Immediate:
        first_line = backend.files[uw_path].splitlines()[0]
        return Immediate(_ok({"files": [uw_path], "exists": True, "first_line": first_line}))

    def _rev1_writer(_prompt: str, backend: Any) -> Writes:
        ver = _uw_ver(backend)
        if ver == 1:
            return Writes(
                _ok(
                    {
                        "files": [draft_path, q_path, uw_path, proposal_path],
                        "summary": "需改赔率至 v2",
                        "sha256": draft_v1_sha,
                        "needs_reunderwrite": True,
                        "underwriting_version": 1,
                    }
                ),
                {draft_path: draft_v1, q_path: DEFAULT_IC_QUESTIONS, proposal_path: DEFAULT_IC_PROPOSAL},
            )
        if ver == 2:
            return Writes(
                _ok(
                    {
                        "files": [draft_path, q_path, uw_path, proposal_path],
                        "summary": "已同步 v2 赔率",
                        "sha256": draft_v2_sha,
                        "needs_reunderwrite": False,
                        "underwriting_version": 2,
                    }
                ),
                {draft_path: draft_v2, q_path: DEFAULT_IC_QUESTIONS, proposal_path: DEFAULT_IC_PROPOSAL},
            )
        return Writes(
            _ok(
                {
                    "files": [draft_path, q_path, uw_path, proposal_path],
                    "summary": "已同步 v3 赔率",
                    "sha256": draft_v3_sha,
                    "needs_reunderwrite": False,
                    "underwriting_version": 3,
                }
            ),
            {draft_path: draft_v3, q_path: DEFAULT_IC_QUESTIONS, proposal_path: DEFAULT_IC_PROPOSAL},
        )

    def _rev2_writer(_prompt: str, backend: Any) -> Writes:
        return Writes(
            _ok(
                {
                    "files": [draft_path, q_path, uw_path, proposal_path],
                    "summary": "需再改赔率至 v3",
                    "sha256": draft_v2_sha,
                    "needs_reunderwrite": True,
                    "underwriting_version": 2,
                }
            ),
            {draft_path: draft_v2, q_path: DEFAULT_IC_QUESTIONS, proposal_path: DEFAULT_IC_PROPOSAL},
        )

    def _rereview1_answer(_prompt: str, backend: Any) -> Immediate:
        if _uw_ver(backend) >= 3:
            return Immediate(
                _ok(
                    {
                        "files": [draft_path, q_path, uw_path],
                        "verdict": "revise",
                        "summary": "第 3 轮复审：退出倍数依据仍不足",
                        "must_fix": ["估值倍数依据不足"],
                        "items": items_revise,
                    }
                )
            )
        return Immediate(
            _ok(
                {
                    "files": [draft_path, q_path, uw_path],
                    "verdict": "revise",
                    "summary": "第 2 轮复审：悲观倍数偏高",
                    "must_fix": ["下调悲观情景倍数"],
                    "items": items_revise,
                }
            )
        )

    def _lang2_writer(_prompt: str, backend: Any) -> Writes:
        cur = backend.files.get(draft_path, draft_v3)
        cur_sha = hashlib.sha256(cur.encode("utf-8")).hexdigest()
        return Writes(
            _ok({"files": [draft_path], "summary": "ok", "sha256": cur_sha}),
            {draft_path: cur},
        )

    def _open_items_writer(prompt: str, _backend: Any) -> Writes:
        return Writes(
            _ok({"files": [open_items_path], "summary": "已写入 1 条未决项"}),
            {open_items_path: prompt},
        )

    items_revise = [
        {"check": n, "result": "revise" if n == 5 else "pass", "reason": "ok"}
        for n in range(1, 10)
    ]
    by_label = {
        "公司背景": Writes(_ok({"files": [bg_path], "summary": "ok"}), {bg_path: "背景" * 200}),
        "行业支线": Writes(_ok({"files": [ind_path], "summary": "ok"}), {ind_path: "行业" * 200}),
        "财务镜头": Writes(
            _ok({"files": [lens_json, lens_md], "summary": "ok"}),
            {lens_json: json.dumps({"lenses": ["l" * 20] * 3}), lens_md: "镜头" * 200},
        ),
        "估值取数": Writes(_ok({"files": [val_data], "summary": "ok"}), {val_data: json.dumps({"pe": 15})}),
        "支线核验": _probe_answer,
        "估值历史与可比": Writes(
            _ok({"files": [val_md, comps_xlsx], "summary": "ok"}),
            {val_md: "估值" * 200, comps_xlsx: "x" * 1200},
        ),
        "bull/bear 快速版": Writes(_ok({"files": [bb_path], "summary": "ok"}), {bb_path: "多空" * 200}),
        "草稿探测": _draft_probe,
        "知识层草案": Writes(
            _ok({"files": [proposal_path], "summary": "ok"}), {proposal_path: DEFAULT_IC_PROPOSAL}
        ),
        "赔率摘要核验": _uw_probe,
        "初筛成稿": Writes(
            _ok(
                {
                    "files": [draft_path, q_path, uw_path],
                    "summary": "成稿 v1",
                    "sha256": draft_v1_sha,
                    "underwriting_version": 1,
                }
            ),
            {draft_path: draft_v1, q_path: DEFAULT_IC_QUESTIONS},
        ),
        "语言审查 1": Writes(
            _ok({"files": [draft_path], "summary": "ok", "sha256": draft_v1_sha}),
            {draft_path: draft_v1},
        ),
        "语言审查 2": _lang2_writer,
        "审稿": Immediate(
            _ok(
                {
                    "files": [draft_path, q_path, uw_path],
                    "verdict": "revise",
                    "summary": "第 1 轮审稿：乐观倍数偏高",
                    "must_fix": ["下调乐观情景倍数"],
                    "items": items_revise,
                }
            )
        ),
        "修订 1": _rev1_writer,
        "复审 1": _rereview1_answer,
        "修订 2": _rev2_writer,
        "审稿未决清单": _open_items_writer,
    }

    init_store = {uw_path: "已保存 thesis 版本 1\n赔率摘要 v1\n"}

    # Run 1: 审稿(1) -> 修订 1(needs_reunderwrite=true) -> pauses with review_rounds=1
    out1, drv1, disp1, bk1 = await _drive_workflow(
        init_store, by_label, default=_generic_writes, progress_path=progress_path
    )
    assert out1.status == "completed", out1.error
    assert out1.result["ok"] is False
    assert out1.result["needs_reunderwrite"] is True
    assert out1.result["review_rounds"] == 1
    assert json.loads(bk1.writes[progress_path])["review_rounds"] == 1
    src1 = f".agents/threads/short-1/workflows/{drv1.wf_task_id}"

    # Main agent updates underwriting-summary.md to v2
    store2 = dict(bk1.writes)
    store2[uw_path] = "已保存 thesis 版本 2\n赔率摘要 v2\n"

    # Run 2 (resume=run1): resumes directly from pause point (skips 初筛成稿 / 语言审查 1 / 审稿),
    # runs 修订 1 -> 复审 1(2) -> 修订 2(needs_reunderwrite=true) -> pauses with review_rounds=2
    out2, drv2, disp2, bk2 = await _drive_workflow(
        store2,
        by_label,
        default=_generic_writes,
        journal_source=src1,
        progress_path=progress_path,
    )
    assert out2.status == "completed", out2.error
    assert out2.result["ok"] is False
    assert out2.result["needs_reunderwrite"] is True
    assert out2.result["review_rounds"] == 2
    assert json.loads(bk2.writes[progress_path])["review_rounds"] == 2
    dispatched2 = [str(c["description"]) for c in disp2.calls]
    assert "初筛成稿" not in dispatched2
    assert "审稿" not in dispatched2
    assert "修订 1" in dispatched2 and "复审 1" in dispatched2 and "修订 2" in dispatched2
    src2 = f".agents/threads/short-1/workflows/{drv2.wf_task_id}"

    # Main agent updates underwriting-summary.md to v3
    store3 = dict(bk2.writes)
    store3[uw_path] = "已保存 thesis 版本 3\n赔率摘要 v3\n"

    # Run 3 (resume=run2): reads back review_rounds=2 from .progress.json and resumes directly
    # from Run 2's pause point (reusing 复审 1's must_fix), runs 修订 1(v3) -> 语言审查 2 ->
    # 复审 1(3, revise) -> PM handoff!
    out3, drv3, disp3, bk3 = await _drive_workflow(
        store3,
        by_label,
        default=_generic_writes,
        journal_source=src2,
        progress_path=progress_path,
    )
    assert out3.status == "completed", out3.error
    res3 = out3.result
    assert res3["ok"] is False
    assert res3["handoff_to_pm"] is True
    assert res3["do_not_resume"] is True
    assert res3["review_rounds"] == 3
    assert res3["review_open_items"] == open_items_path
    assert res3["open_items"] == ["估值倍数依据不足"]
    assert "不要再续跑" in res3["pm_instruction"]
    assert "向用户报告剩余问题" in res3["pm_instruction"]
    assert open_items_path in bk3.writes
    assert "估值倍数依据不足" in bk3.writes[open_items_path]
    assert json.loads(bk3.writes[progress_path])["review_rounds"] == 3

    dispatched3 = [str(c["description"]) for c in disp3.calls]
    for cached in ("公司背景", "行业支线", "财务镜头", "估值取数", "初筛成稿", "语言审查 1", "审稿"):
        assert cached not in dispatched3, f"{cached} must not re-run on Run 3"
    assert dispatched3.index("修订 1") < dispatched3.index("语言审查 2") < dispatched3.index("复审 1")
    assert "审稿未决清单" in dispatched3


@pytest.mark.asyncio
async def test_normal_resume_with_changed_underwriting_summary_reruns_initial_draft() -> None:
    """Codex high 1: on a normal resume (e.g. after 审稿 block, NOT a needs_reunderwrite=true
    pause), changing underwriting-summary.md MUST invalidate 初筛成稿 so it re-runs with
    the new summary instead of reusing a stale draft."""
    from tests.unit.dalton.test_check_done import (
        DEFAULT_IC_DRAFT,
        DEFAULT_IC_PROPOSAL,
        DEFAULT_IC_QUESTIONS,
    )

    bg_path = "./drafts/2026-10-23-background.md"
    ind_path = "./research/2026-10-23-ic/industry.md"
    lens_json = "./research/2026-10-23-ic/lenses.json"
    lens_md = "./drafts/2026-10-23-lenses.md"
    val_data = "./research/2026-10-23-ic/valuation-data.json"
    val_md = "./research/2026-10-23-ic/valuation.md"
    comps_xlsx = "./research/2026-10-23-ic/comps.xlsx"
    bb_path = "./research/2026-10-23-ic/bullbear-quick.md"
    q_path = "./research/2026-10-23-ic/questions.md"
    proposal_path = "./research/2026-10-23-ic/knowledge-proposal.json"
    uw_path = "./research/2026-10-23-ic/underwriting-summary.md"
    draft_path = "./drafts/2026-10-23-initial-coverage.md"
    progress_path = "./research/2026-10-23-ic/.progress.json"

    draft_v1 = DEFAULT_IC_DRAFT + "\nnormal-v1\n"
    draft_v1_sha = hashlib.sha256(draft_v1.encode("utf-8")).hexdigest()
    draft_v2 = DEFAULT_IC_DRAFT + "\nnormal-v2\n"
    draft_v2_sha = hashlib.sha256(draft_v2.encode("utf-8")).hexdigest()

    def _uw_ver(backend: Any) -> int:
        return 2 if "版本 2" in backend.files.get(uw_path, "").splitlines()[0] else 1

    def _probe_answer(prompt: str, _backend: Any) -> Immediate:
        paths = [
            line[2:].split("（")[0].strip()
            for line in prompt.splitlines()
            if line.startswith("- ") and "|" not in line
        ]
        return Immediate(_ok({"files": [f"{p}|ok" for p in paths]}))

    def _draft_writer(_prompt: str, backend: Any) -> Writes:
        if _uw_ver(backend) == 1:
            return Writes(
                _ok({"files": [draft_path, q_path, uw_path], "summary": "v1", "sha256": draft_v1_sha, "underwriting_version": 1}),
                {draft_path: draft_v1, q_path: DEFAULT_IC_QUESTIONS},
            )
        return Writes(
            _ok({"files": [draft_path, q_path, uw_path], "summary": "v2", "sha256": draft_v2_sha, "underwriting_version": 2}),
            {draft_path: draft_v2, q_path: DEFAULT_IC_QUESTIONS},
        )

    def _lang_writer(_prompt: str, backend: Any) -> Writes:
        cur = backend.files[draft_path]
        sha = hashlib.sha256(cur.encode("utf-8")).hexdigest()
        return Writes(_ok({"files": [draft_path], "summary": "ok", "sha256": sha}), {draft_path: cur})

    items_ok = [{"check": n, "result": "pass", "reason": "ok"} for n in range(1, 10)]

    def _review_answer(_prompt: str, backend: Any) -> Immediate:
        if _uw_ver(backend) == 1:
            return Immediate(
                _ok(
                    {
                        "files": [draft_path, q_path, uw_path],
                        "verdict": "block",
                        "summary": "赔率前提需重审",
                        "must_fix": ["重算赔率"],
                        "items": items_ok,
                    }
                )
            )
        return Immediate(
            _ok(
                {
                    "files": [draft_path, q_path, uw_path],
                    "verdict": "pass",
                    "summary": "v2 通过",
                    "must_fix": [],
                    "items": items_ok,
                }
            )
        )

    def _verify_all(prompt: str, backend: Any) -> Immediate:
        paths = [line[2:].strip() for line in prompt.splitlines() if line.startswith("- ")]
        out = []
        for p in paths:
            content = backend.files.get(p, "sidecar")
            out.append(f"{p}|{hashlib.sha256(content.encode('utf-8')).hexdigest()}")
        return Immediate(_ok({"files": out}))

    by_label = {
        "公司背景": Writes(_ok({"files": [bg_path], "summary": "ok"}), {bg_path: "背景" * 200}),
        "行业支线": Writes(_ok({"files": [ind_path], "summary": "ok"}), {ind_path: "行业" * 200}),
        "财务镜头": Writes(
            _ok({"files": [lens_json, lens_md], "summary": "ok"}),
            {lens_json: json.dumps({"lenses": ["l" * 20] * 3}), lens_md: "镜头" * 200},
        ),
        "估值取数": Writes(_ok({"files": [val_data], "summary": "ok"}), {val_data: json.dumps({"pe": 15})}),
        "支线核验": _probe_answer,
        "估值历史与可比": Writes(
            _ok({"files": [val_md, comps_xlsx], "summary": "ok"}),
            {val_md: "估值" * 200, comps_xlsx: "x" * 1200},
        ),
        "bull/bear 快速版": Writes(_ok({"files": [bb_path], "summary": "ok"}), {bb_path: "多空" * 200}),
        "草稿探测": lambda _p, bk: Immediate(
            _ok({"files": [draft_path], "draft_content": bk.files.get(draft_path, "absent")})
        ),
        "知识层草案": Writes(
            _ok({"files": [proposal_path], "summary": "ok"}), {proposal_path: DEFAULT_IC_PROPOSAL}
        ),
        "赔率摘要核验": lambda _p, bk: Immediate(
            _ok({"files": [uw_path], "exists": True, "first_line": bk.files[uw_path].splitlines()[0]})
        ),
        "赔率摘要复核": lambda _p, bk: Immediate(
            _ok({"files": [uw_path, draft_path], "exists": True, "first_line": bk.files[uw_path].splitlines()[0]})
        ),
        "初筛成稿": _draft_writer,
        "语言审查 1": _lang_writer,
        "语言审查 2": _lang_writer,
        "审稿": _review_answer,
        "笔记语言审查": Immediate(_ok({"files": [bg_path], "summary": "ok"})),
        "产物核验": _verify_all,
    }

    # Run 1: 审稿 returns block (NOT needs_reunderwrite pause)
    out1, drv1, _disp1, bk1 = await _drive_workflow(
        {uw_path: "已保存 thesis 版本 1\n赔率摘要 v1\n"},
        by_label,
        default=_generic_writes,
        progress_path=progress_path,
    )
    assert out1.status == "completed", out1.error
    assert out1.result["ok"] is False
    assert "blocked" in out1.result and not out1.result.get("needs_reunderwrite")
    src1 = f".agents/threads/short-1/workflows/{drv1.wf_task_id}"

    # Main agent updates underwriting-summary.md to v2 while leaving draft_v1 untouched
    store2 = dict(bk1.writes)
    store2[uw_path] = "已保存 thesis 版本 2\n赔率摘要 v2\n"

    # Run 2 (normal resume): 初筛成稿 MUST re-run (branches still cached)
    out2, _drv2, disp2, _bk2 = await _drive_workflow(
        store2,
        by_label,
        default=_generic_writes,
        journal_source=src1,
        progress_path=progress_path,
    )
    assert out2.status == "completed", out2.error
    assert out2.result["ok"] is True, out2.result["incomplete"]
    dispatched2 = [str(c["description"]) for c in disp2.calls]
    assert "初筛成稿" in dispatched2, "normal resume must re-run 初筛成稿 when underwriting-summary.md changed"
    for cached in ("公司背景", "行业支线", "财务镜头", "估值取数", "估值历史与可比", "bull/bear 快速版", "知识层草案"):
        assert cached not in dispatched2


@pytest.mark.asyncio
async def test_revision_timeout_resume_continues_from_last_valid_review_without_rerunning_first_review() -> None:
    """Codex high 2: 审稿(revise, r1) -> 修订 1(edits draft) -> 复审 1(revise, r2) ->
    修订 2 times out. Resuming MUST replay 审稿 / 修订 1 / 复审 1 (not re-dispatch 审稿
    and burn round 3), run 修订 2 with 复审 1's must_fix -> 语言审查 2 -> 复审 2(round 3)
    on the revised draft, and pass without triggering a 4th review."""
    from tests.unit.dalton.test_check_done import (
        DEFAULT_IC_DRAFT,
        DEFAULT_IC_PROPOSAL,
        DEFAULT_IC_QUESTIONS,
    )

    bg_path = "./drafts/2026-10-23-background.md"
    ind_path = "./research/2026-10-23-ic/industry.md"
    lens_json = "./research/2026-10-23-ic/lenses.json"
    lens_md = "./drafts/2026-10-23-lenses.md"
    val_data = "./research/2026-10-23-ic/valuation-data.json"
    val_md = "./research/2026-10-23-ic/valuation.md"
    comps_xlsx = "./research/2026-10-23-ic/comps.xlsx"
    bb_path = "./research/2026-10-23-ic/bullbear-quick.md"
    q_path = "./research/2026-10-23-ic/questions.md"
    proposal_path = "./research/2026-10-23-ic/knowledge-proposal.json"
    uw_path = "./research/2026-10-23-ic/underwriting-summary.md"
    draft_path = "./drafts/2026-10-23-initial-coverage.md"
    progress_path = "./research/2026-10-23-ic/.progress.json"

    draft_v1 = DEFAULT_IC_DRAFT + "\ntimeout-v1\n"
    draft_v1_sha = hashlib.sha256(draft_v1.encode("utf-8")).hexdigest()
    draft_v2 = DEFAULT_IC_DRAFT + "\ntimeout-v2\n"
    draft_v2_sha = hashlib.sha256(draft_v2.encode("utf-8")).hexdigest()
    draft_v3 = DEFAULT_IC_DRAFT + "\ntimeout-v3\n"
    draft_v3_sha = hashlib.sha256(draft_v3.encode("utf-8")).hexdigest()
    draft_v3_lang2 = DEFAULT_IC_DRAFT + "\ntimeout-v3-lang2\n"
    draft_v3_lang2_sha = hashlib.sha256(draft_v3_lang2.encode("utf-8")).hexdigest()

    items_revise = [
        {"check": n, "result": "revise" if n == 5 else "pass", "reason": "ok"}
        for n in range(1, 10)
    ]
    items_pass = [{"check": n, "result": "pass", "reason": "ok"} for n in range(1, 10)]

    def _probe_answer(prompt: str, _backend: Any) -> Immediate:
        paths = [
            line[2:].split("（")[0].strip()
            for line in prompt.splitlines()
            if line.startswith("- ") and "|" not in line
        ]
        return Immediate(_ok({"files": [f"{p}|ok" for p in paths]}))

    def _verify_all(prompt: str, backend: Any) -> Immediate:
        paths = [line[2:].strip() for line in prompt.splitlines() if line.startswith("- ")]
        out = []
        for p in paths:
            content = backend.files.get(p, "sidecar")
            out.append(f"{p}|{hashlib.sha256(content.encode('utf-8')).hexdigest()}")
        return Immediate(_ok({"files": out}))

    rev2_should_timeout = True
    rev2_prompts: list[str] = []
    rereview2_prompts: list[str] = []

    def _rev2_handler(prompt: str, _backend: Any) -> Any:
        rev2_prompts.append(prompt)
        if rev2_should_timeout:
            return Fail("child timed out")
        return Writes(
            _ok(
                {
                    "files": [draft_path, q_path, uw_path, proposal_path],
                    "summary": "第 2 轮修订完成",
                    "sha256": draft_v3_sha,
                    "needs_reunderwrite": False,
                    "underwriting_version": 1,
                }
            ),
            {draft_path: draft_v3, q_path: DEFAULT_IC_QUESTIONS, proposal_path: DEFAULT_IC_PROPOSAL},
        )

    def _rereview2_handler(prompt: str, _backend: Any) -> Immediate:
        rereview2_prompts.append(prompt)
        return Immediate(
            _ok(
                {
                    "files": [draft_path, q_path, uw_path],
                    "verdict": "pass",
                    "summary": "第 3 轮复审通过",
                    "must_fix": [],
                    "items": items_pass,
                }
            )
        )

    by_label = {
        "公司背景": Writes(_ok({"files": [bg_path], "summary": "ok"}), {bg_path: "背景" * 200}),
        "行业支线": Writes(_ok({"files": [ind_path], "summary": "ok"}), {ind_path: "行业" * 200}),
        "财务镜头": Writes(
            _ok({"files": [lens_json, lens_md], "summary": "ok"}),
            {lens_json: json.dumps({"lenses": ["l" * 20] * 3}), lens_md: "镜头" * 200},
        ),
        "估值取数": Writes(_ok({"files": [val_data], "summary": "ok"}), {val_data: json.dumps({"pe": 15})}),
        "支线核验": _probe_answer,
        "估值历史与可比": Writes(
            _ok({"files": [val_md, comps_xlsx], "summary": "ok"}),
            {val_md: "估值" * 200, comps_xlsx: "x" * 1200},
        ),
        "bull/bear 快速版": Writes(_ok({"files": [bb_path], "summary": "ok"}), {bb_path: "多空" * 200}),
        "草稿探测": lambda _p, bk: Immediate(
            _ok({"files": [draft_path], "draft_content": bk.files.get(draft_path, "absent")})
        ),
        "知识层草案": Writes(
            _ok({"files": [proposal_path], "summary": "ok"}), {proposal_path: DEFAULT_IC_PROPOSAL}
        ),
        "赔率摘要核验": lambda _p, bk: Immediate(
            _ok({"files": [uw_path], "exists": True, "first_line": bk.files[uw_path].splitlines()[0]})
        ),
        "赔率摘要复核": lambda _p, bk: Immediate(
            _ok({"files": [uw_path, draft_path], "exists": True, "first_line": bk.files[uw_path].splitlines()[0]})
        ),
        "初筛成稿": Writes(
            _ok({"files": [draft_path, q_path, uw_path], "summary": "v1", "sha256": draft_v1_sha, "underwriting_version": 1}),
            {draft_path: draft_v1, q_path: DEFAULT_IC_QUESTIONS},
        ),
        "语言审查 1": Writes(
            _ok({"files": [draft_path], "summary": "l1", "sha256": draft_v1_sha}),
            {draft_path: draft_v1},
        ),
        "审稿": Immediate(
            _ok(
                {
                    "files": [draft_path, q_path, uw_path],
                    "verdict": "revise",
                    "summary": "r1 revise",
                    "must_fix": ["首审问题 A"],
                    "items": items_revise,
                }
            )
        ),
        "修订 1": Writes(
            _ok(
                {
                    "files": [draft_path, q_path, uw_path, proposal_path],
                    "summary": "r1 fixed",
                    "sha256": draft_v2_sha,
                    "needs_reunderwrite": False,
                    "underwriting_version": 1,
                }
            ),
            {draft_path: draft_v2, q_path: DEFAULT_IC_QUESTIONS, proposal_path: DEFAULT_IC_PROPOSAL},
        ),
        "复审 1": Immediate(
            _ok(
                {
                    "files": [draft_path, q_path, uw_path],
                    "verdict": "revise",
                    "summary": "r2 revise",
                    "must_fix": ["第 2 轮复审遗留项 B"],
                    "items": items_revise,
                }
            )
        ),
        "修订 2": _rev2_handler,
        "语言审查 2": Writes(
            _ok({"files": [draft_path], "summary": "l2 polished", "sha256": draft_v3_lang2_sha}),
            {draft_path: draft_v3_lang2},
        ),
        "复审 2": _rereview2_handler,
        "笔记语言审查": Immediate(_ok({"files": [bg_path], "summary": "ok"})),
        "产物核验": _verify_all,
    }

    # Run 1: 审稿(1) -> 修订 1(v2) -> 复审 1(2, revise) -> 修订 2 times out
    out1, drv1, _disp1, bk1 = await _drive_workflow(
        {uw_path: "已保存 thesis 版本 1\n赔率摘要 v1\n"},
        by_label,
        default=_generic_writes,
        progress_path=progress_path,
    )
    assert out1.status == "completed", out1.error
    assert out1.result["ok"] is False
    assert out1.result["review_rounds"] == 2
    assert json.loads(bk1.writes[progress_path])["review_rounds"] == 2
    src1 = f".agents/threads/short-1/workflows/{drv1.wf_task_id}"

    # Run 2 (resume): 修订 2 succeeds; 审稿/修订 1/复审 1 MUST replay without burning round 3
    rev2_should_timeout = False
    out2, _drv2, disp2, _bk2 = await _drive_workflow(
        dict(bk1.writes),
        by_label,
        default=_generic_writes,
        journal_source=src1,
        progress_path=progress_path,
    )
    assert out2.status == "completed", out2.error
    assert out2.result["ok"] is True, out2.result["incomplete"]
    assert out2.result["review_rounds"] == 3
    dispatched2 = [str(c["description"]) for c in disp2.calls]
    for cached in ("初筛成稿", "语言审查 1", "审稿", "修订 1", "复审 1"):
        assert cached not in dispatched2, f"{cached} must replay on revision-timeout resume"
    assert dispatched2.index("修订 2") < dispatched2.index("语言审查 2") < dispatched2.index("复审 2")
    assert "终稿审稿" not in dispatched2, "round-3 pass after 语言审查 2 must not trigger a 4th review"
    assert "第 2 轮复审遗留项 B" in rev2_prompts[-1], "修订 2 must inherit 复审 1's must_fix"
    assert draft_v3_lang2_sha in rereview2_prompts[-1], "round 3 复审 2 must review the revised & polished draft"


@pytest.mark.asyncio
async def test_read_only_probe_and_reviewer_replays_do_not_rewrite_recorded_artifact_hashes() -> None:
    """Codex simplifier 2: replaying a read-only probe (check_files=False) or a
    report reviewer must keep its recorded artifact hashes instead of overwriting
    them with current disk hashes."""
    from src.dalton.workflows.journal import WorkflowJournal, prompt_digest

    draft_path = "drafts/2026-10-23-initial-coverage.md"
    v1_sha = hashlib.sha256(b"draft v1").hexdigest()
    v2_sha = hashlib.sha256(b"draft v2").hexdigest()
    run1 = ".agents/threads/short-1/workflows/wf-run-1"
    probe_prompt = "verify files"
    review_prompt = "review draft"
    items_revise = [
        {"check": n, "result": "revise" if n == 5 else "pass", "reason": "ok"}
        for n in range(1, 10)
    ]

    store: dict[str, str] = {
        draft_path: "draft v2",
        f"{run1}/journal/支线核验.json": json.dumps(
            {
                "label": "支线核验",
                "dispatches": [
                    {
                        "seq": 1,
                        "label": "支线核验",
                        "subagent_type": "dalton-evidence",
                        "prompt_sha256": prompt_digest(probe_prompt),
                        "status": "ok",
                        "result": {"files": [f"{draft_path}|ok"]},
                        "artifacts": [{"path": draft_path, "sha256": v1_sha}],
                        "replayable": True,
                    }
                ],
            }
        ),
        f"{run1}/journal/审稿.json": json.dumps(
            {
                "label": "审稿",
                "dispatches": [
                    {
                        "seq": 2,
                        "label": "审稿",
                        "subagent_type": "dalton-reviewer",
                        "prompt_sha256": prompt_digest(review_prompt),
                        "status": "ok",
                        "result": {
                            "files": [draft_path],
                            "verdict": "revise",
                            "summary": "revise",
                            "must_fix": ["fix"],
                            "items": items_revise,
                        },
                        "artifacts": [{"path": draft_path, "sha256": v1_sha}],
                        "review_draft": draft_path,
                        "draft_sha256": v1_sha,
                        "replayable": True,
                    }
                ],
            }
        ),
        f"{run1}/journal/修订_1.json": json.dumps(
            {
                "label": "修订 1",
                "dispatches": [
                    {
                        "seq": 3,
                        "label": "修订 1",
                        "subagent_type": "general-purpose",
                        "prompt_sha256": prompt_digest("revise draft"),
                        "status": "ok",
                        "result": {"files": [draft_path], "summary": "updated"},
                        "artifacts": [{"path": draft_path, "sha256": v2_sha}],
                        "replayable": True,
                    }
                ],
            }
        ),
    }

    j2 = WorkflowJournal(
        make_fs_backend(store),
        base_rel=".agents/threads/short-1/workflows/wf-run-2",
        run_id="wf-run-2",
        workflow="initial-coverage",
        journal_source=run1,
    )
    probe_hit = await j2.find_replayable(
        "支线核验", probe_prompt, subagent_type="dalton-evidence", check_files=False
    )
    assert probe_hit is not None
    assert probe_hit["artifacts"] == [{"path": draft_path, "sha256": v1_sha}]

    rev_hit = await j2.find_replayable(
        "审稿", review_prompt, subagent_type="dalton-reviewer", check_files=True
    )
    assert rev_hit is not None
    assert rev_hit["artifacts"] == [{"path": draft_path, "sha256": v1_sha}]
    assert rev_hit["draft_sha256"] == v1_sha


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _ic_resume_fixture() -> tuple[dict[str, str], dict[str, Any]]:
    """Shared path table and base branch/probe handlers for initial-coverage resume tests."""
    from tests.unit.dalton.test_check_done import DEFAULT_IC_PROPOSAL

    paths = {
        "bg": "./drafts/2026-10-23-background.md",
        "ind": "./research/2026-10-23-ic/industry.md",
        "lens_json": "./research/2026-10-23-ic/lenses.json",
        "lens_md": "./drafts/2026-10-23-lenses.md",
        "val_data": "./research/2026-10-23-ic/valuation-data.json",
        "val_md": "./research/2026-10-23-ic/valuation.md",
        "comps_xlsx": "./research/2026-10-23-ic/comps.xlsx",
        "bb": "./research/2026-10-23-ic/bullbear-quick.md",
        "q": "./research/2026-10-23-ic/questions.md",
        "proposal": "./research/2026-10-23-ic/knowledge-proposal.json",
        "uw": "./research/2026-10-23-ic/underwriting-summary.md",
        "draft": "./drafts/2026-10-23-initial-coverage.md",
        "progress": "./research/2026-10-23-ic/.progress.json",
        "open_items": "./research/2026-10-23-ic/review-open-items.md",
    }

    def _probe(prompt: str, _bk: Any) -> Immediate:
        items = [
            line[2:].split("（")[0].strip()
            for line in prompt.splitlines()
            if line.startswith("- ") and "|" not in line
        ]
        return Immediate(_ok({"files": [f"{p}|ok" for p in items]}))

    def _verify(prompt: str, bk: Any) -> Immediate:
        items = [line[2:].strip() for line in prompt.splitlines() if line.startswith("- ")]
        return Immediate(
            _ok(
                {
                    "files": [
                        f"{p}|{hashlib.sha256(bk.files.get(p, 'sidecar').encode('utf-8')).hexdigest()}"
                        for p in items
                    ]
                }
            )
        )

    base: dict[str, Any] = {
        "公司背景": Writes(_ok({"files": [paths["bg"]], "summary": "ok"}), {paths["bg"]: "背景" * 200}),
        "行业支线": Writes(_ok({"files": [paths["ind"]], "summary": "ok"}), {paths["ind"]: "行业" * 200}),
        "财务镜头": Writes(
            _ok({"files": [paths["lens_json"], paths["lens_md"]], "summary": "ok"}),
            {paths["lens_json"]: json.dumps({"lenses": ["l" * 20] * 3}), paths["lens_md"]: "镜头" * 200},
        ),
        "估值取数": Writes(_ok({"files": [paths["val_data"]], "summary": "ok"}), {paths["val_data"]: json.dumps({"pe": 15})}),
        "支线核验": _probe,
        "估值历史与可比": Writes(
            _ok({"files": [paths["val_md"], paths["comps_xlsx"]], "summary": "ok"}),
            {paths["val_md"]: "估值" * 200, paths["comps_xlsx"]: "x" * 1200},
        ),
        "bull/bear 快速版": Writes(_ok({"files": [paths["bb"]], "summary": "ok"}), {paths["bb"]: "多空" * 200}),
        "草稿探测": lambda _p, bk: Immediate(
            _ok({"files": [paths["draft"]], "draft_content": bk.files.get(paths["draft"], "absent")})
        ),
        "知识层草案": Writes(
            _ok({"files": [paths["proposal"]], "summary": "ok"}),
            {paths["proposal"]: DEFAULT_IC_PROPOSAL},
        ),
        "赔率摘要核验": lambda _p, bk: Immediate(
            _ok({"files": [paths["uw"]], "exists": True, "first_line": bk.files[paths["uw"]].splitlines()[0]})
        ),
        "赔率摘要复核": lambda _p, bk: Immediate(
            _ok({"files": [paths["uw"], paths["draft"]], "exists": True, "first_line": bk.files[paths["uw"]].splitlines()[0]})
        ),
        "审稿未决清单": lambda prompt, _bk: Writes(
            _ok({"files": [paths["open_items"]], "summary": "ok"}),
            {paths["open_items"]: prompt},
        ),
        "产物核验": _verify,
    }
    return paths, base


@pytest.mark.asyncio
async def test_round3_pass_notes_timeout_resume_finishes_instead_of_pm_handoff() -> None:
    """Codex high 1 & Grok high 1:
    - Case A: revise -> revise -> pass (round 3), then 笔记语言审查 times out.
      Resume must recognize round 3's pass for the current draft hash, finish
      笔记语言审查 + 产物核验 with ok=True (no PM handoff, no 4th review), and
      record the pass with current disk sha256 in the resumed run's journal.
    - Case B: revise -> revise -> revise (round 3), then 审稿未决清单 times out.
      Resume must hand off to PM using round 3's must_fix (not round 1's stale must_fix)."""
    from tests.unit.dalton.test_check_done import (
        DEFAULT_IC_DRAFT,
        DEFAULT_IC_PROPOSAL,
        DEFAULT_IC_QUESTIONS,
    )

    p, base = _ic_resume_fixture()
    v1 = DEFAULT_IC_DRAFT + "\nr3-v1\n"
    v2 = DEFAULT_IC_DRAFT + "\nr3-v2\n"
    v3 = DEFAULT_IC_DRAFT + "\nr3-v3\n"
    v3_l2 = DEFAULT_IC_DRAFT + "\nr3-v3-lang2\n"
    sha = _sha256
    items_revise = [{"check": n, "result": "revise" if n == 5 else "pass", "reason": "ok"} for n in range(1, 10)]
    items_pass = [{"check": n, "result": "pass", "reason": "ok"} for n in range(1, 10)]

    # --- Case A: round 3 pass, 笔记语言审查 times out ---
    notes_fail = True

    def _notes_handler(_prompt: str, _bk: Any) -> Any:
        if notes_fail:
            return Fail("notes timeout")
        return Immediate(_ok({"files": [p["bg"]], "summary": "notes ok"}))

    by_label_a = {
        **base,
        "初筛成稿": Writes(
            _ok({"files": [p["draft"], p["q"], p["uw"]], "summary": "v1", "sha256": sha(v1), "underwriting_version": 1}),
            {p["draft"]: v1, p["q"]: DEFAULT_IC_QUESTIONS},
        ),
        "语言审查 1": Writes(_ok({"files": [p["draft"]], "summary": "l1", "sha256": sha(v1)}), {p["draft"]: v1}),
        "审稿": Immediate(
            _ok({"files": [p["draft"], p["q"], p["uw"]], "verdict": "revise", "summary": "r1", "must_fix": ["首审问题 A"], "items": items_revise})
        ),
        "修订 1": Writes(
            _ok({"files": [p["draft"], p["q"], p["uw"], p["proposal"]], "summary": "f1", "sha256": sha(v2), "needs_reunderwrite": False, "underwriting_version": 1}),
            {p["draft"]: v2, p["q"]: DEFAULT_IC_QUESTIONS, p["proposal"]: DEFAULT_IC_PROPOSAL},
        ),
        "复审 1": Immediate(
            _ok({"files": [p["draft"], p["q"], p["uw"]], "verdict": "revise", "summary": "r2", "must_fix": ["次轮问题 B"], "items": items_revise})
        ),
        "修订 2": Writes(
            _ok({"files": [p["draft"], p["q"], p["uw"], p["proposal"]], "summary": "f2", "sha256": sha(v3), "needs_reunderwrite": False, "underwriting_version": 1}),
            {p["draft"]: v3, p["q"]: DEFAULT_IC_QUESTIONS, p["proposal"]: DEFAULT_IC_PROPOSAL},
        ),
        "语言审查 2": Writes(_ok({"files": [p["draft"]], "summary": "l2", "sha256": sha(v3_l2)}), {p["draft"]: v3_l2}),
        "复审 2": Immediate(
            _ok({"files": [p["draft"], p["q"], p["uw"]], "verdict": "pass", "summary": "r3 pass", "must_fix": [], "items": items_pass})
        ),
        "笔记语言审查": _notes_handler,
    }
    out1, drv1, _disp1, bk1 = await _drive_workflow(
        {p["uw"]: "已保存 thesis 版本 1\n赔率摘要 v1\n"},
        by_label_a,
        default=_generic_writes,
        progress_path=p["progress"],
    )
    assert out1.result["ok"] is False
    assert out1.result["review_rounds"] == 3
    assert "handoff_to_pm" not in out1.result
    src1 = f".agents/threads/short-1/workflows/{drv1.wf_task_id}"

    notes_fail = False
    out2, drv2, disp2, bk2 = await _drive_workflow(
        dict(bk1.writes),
        by_label_a,
        default=_generic_writes,
        journal_source=src1,
        progress_path=p["progress"],
    )
    assert out2.status == "completed", out2.error
    assert out2.result["ok"] is True, out2.result["incomplete"]
    assert "handoff_to_pm" not in out2.result
    assert out2.result["review_rounds"] == 3
    dispatched2 = [str(c["description"]) for c in disp2.calls]
    assert "笔记语言审查" in dispatched2
    for skipped in ("初筛成稿", "语言审查 1", "审稿", "修订 1", "复审 1", "修订 2", "复审 2", "语言审查 2", "终稿审稿", "审稿未决清单"):
        assert skipped not in dispatched2, f"{skipped} must not re-run when round-3 pass already matches disk"
    replayed_rev = _journal_entry_of(bk2, drv2, "审稿")
    assert replayed_rev["result"]["verdict"] == "pass"
    assert replayed_rev["draft_sha256"] == sha(v3_l2)

    # --- Case B: round 3 revise, 审稿未决清单 times out -> resume hands off round 3 must_fix ---
    open_fail = True

    def _open_handler(prompt: str, _bk: Any) -> Any:
        if open_fail:
            return Fail("open items timeout")
        return Writes(_ok({"files": [p["open_items"]], "summary": "ok"}), {p["open_items"]: prompt})

    by_label_b = {
        **by_label_a,
        "复审 2": Immediate(
            _ok({"files": [p["draft"], p["q"], p["uw"]], "verdict": "revise", "summary": "r3 revise", "must_fix": ["终轮未决项 C"], "items": items_revise})
        ),
        "审稿未决清单": _open_handler,
    }
    out_b1, drv_b1, _disp_b1, bk_b1 = await _drive_workflow(
        {p["uw"]: "已保存 thesis 版本 1\n赔率摘要 v1\n"},
        by_label_b,
        default=_generic_writes,
        progress_path=p["progress"],
    )
    assert out_b1.result["review_rounds"] == 3
    assert out_b1.result["review_open_items"] is None
    src_b1 = f".agents/threads/short-1/workflows/{drv_b1.wf_task_id}"

    open_fail = False
    out_b2, _drv_b2, disp_b2, _bk_b2 = await _drive_workflow(
        dict(bk_b1.writes),
        by_label_b,
        default=_generic_writes,
        journal_source=src_b1,
        progress_path=p["progress"],
    )
    assert out_b2.result["handoff_to_pm"] is True
    assert out_b2.result["do_not_resume"] is True
    assert out_b2.result["review_rounds"] == 3
    assert out_b2.result["open_items"] == ["终轮未决项 C"]
    assert "首审问题 A" not in out_b2.result["open_items"]
    assert "审稿" not in [str(c["description"]) for c in disp_b2.calls]


@pytest.mark.asyncio
async def test_reunderwrite_pause_retained_across_revision_and_rereview_timeouts() -> None:
    """Codex high 2: after pausing for needs_reunderwrite=true at round 2, if the
    resumed run fails during 修订 1 (or after 修订 1 during 复审 1), the pause point
    (paused draft sha + original must_fix) is preserved until BOTH 修订 and 复审 succeed."""
    from tests.unit.dalton.test_check_done import (
        DEFAULT_IC_DRAFT,
        DEFAULT_IC_PROPOSAL,
        DEFAULT_IC_QUESTIONS,
    )

    p, base = _ic_resume_fixture()
    v1 = DEFAULT_IC_DRAFT + "\nreuw-v1\n"
    v2 = DEFAULT_IC_DRAFT + "\nreuw-v2\n"
    v2_paused = DEFAULT_IC_DRAFT + "\nreuw-v2-paused\n"
    v3 = DEFAULT_IC_DRAFT + "\nreuw-v3\n"
    v3_l2 = DEFAULT_IC_DRAFT + "\nreuw-v3-l2\n"
    sha = _sha256
    items_revise = [{"check": n, "result": "revise" if n == 5 else "pass", "reason": "ok"} for n in range(1, 10)]
    items_pass = [{"check": n, "result": "pass", "reason": "ok"} for n in range(1, 10)]

    rev1_mode = "r1"
    rereview1_mode = "r2_revise"
    rev1_prompts: list[str] = []

    def _rev1(prompt: str, bk: Any) -> Any:
        rev1_prompts.append(prompt)
        if rev1_mode == "r1":
            return Writes(
                _ok({"files": [p["draft"], p["q"], p["uw"], p["proposal"]], "summary": "f1", "sha256": sha(v2), "needs_reunderwrite": False, "underwriting_version": 1}),
                {p["draft"]: v2, p["q"]: DEFAULT_IC_QUESTIONS, p["proposal"]: DEFAULT_IC_PROPOSAL},
            )
        if rev1_mode == "timeout":
            return Fail("resumed revision timed out")
        return Writes(
            _ok({"files": [p["draft"], p["q"], p["uw"], p["proposal"]], "summary": "f-v2", "sha256": sha(v3), "needs_reunderwrite": False, "underwriting_version": 2}),
            {p["draft"]: v3, p["q"]: DEFAULT_IC_QUESTIONS, p["proposal"]: DEFAULT_IC_PROPOSAL},
        )

    def _rereview1(_prompt: str, _bk: Any) -> Any:
        if rereview1_mode == "r2_revise":
            return Immediate(
                _ok({"files": [p["draft"], p["q"], p["uw"]], "verdict": "revise", "summary": "r2", "must_fix": ["原赔率项 P", "原非赔率项 Q"], "items": items_revise})
            )
        if rereview1_mode == "timeout":
            return Fail("rereview timed out")
        return Immediate(
            _ok({"files": [p["draft"], p["q"], p["uw"]], "verdict": "pass", "summary": "r3 pass", "must_fix": [], "items": items_pass})
        )

    by_label = {
        **base,
        "初筛成稿": Writes(
            _ok({"files": [p["draft"], p["q"], p["uw"]], "summary": "v1", "sha256": sha(v1), "underwriting_version": 1}),
            {p["draft"]: v1, p["q"]: DEFAULT_IC_QUESTIONS},
        ),
        "语言审查 1": Writes(_ok({"files": [p["draft"]], "summary": "l1", "sha256": sha(v1)}), {p["draft"]: v1}),
        "审稿": Immediate(
            _ok({"files": [p["draft"], p["q"], p["uw"]], "verdict": "revise", "summary": "r1", "must_fix": ["首轮项 A"], "items": items_revise})
        ),
        "修订 1": _rev1,
        "复审 1": _rereview1,
        "修订 2": Writes(
            _ok({"files": [p["draft"], p["q"], p["uw"], p["proposal"]], "summary": "pause", "sha256": sha(v2_paused), "needs_reunderwrite": True, "underwriting_version": 1}),
            {p["draft"]: v2_paused, p["q"]: DEFAULT_IC_QUESTIONS, p["proposal"]: DEFAULT_IC_PROPOSAL},
        ),
        "语言审查 2": Writes(_ok({"files": [p["draft"]], "summary": "l2", "sha256": sha(v3_l2)}), {p["draft"]: v3_l2}),
        "笔记语言审查": Immediate(_ok({"files": [p["bg"]], "summary": "ok"})),
    }

    # Run 1: 审稿(1) -> 修订 1 -> 复审 1(2) -> 修订 2 pauses with needs_reunderwrite=true
    out1, drv1, _disp1, bk1 = await _drive_workflow(
        {p["uw"]: "已保存 thesis 版本 1\n赔率摘要 v1\n"},
        by_label,
        default=_generic_writes,
        progress_path=p["progress"],
    )
    assert out1.result["needs_reunderwrite"] is True
    assert out1.result["review_rounds"] == 2
    assert out1.result["reunderwrite_pause"]["draft_sha256"] == sha(v2_paused)
    src1 = f".agents/threads/short-1/workflows/{drv1.wf_task_id}"

    # Main agent updates underwriting-summary.md to v2
    store2 = dict(bk1.writes)
    store2[p["uw"]] = "已保存 thesis 版本 2\n赔率摘要 v2\n"

    # Run 2: resumed 修订 1 times out -> must keep reunderwrite_pause and stay at 2 rounds
    rev1_mode = "timeout"
    out2, drv2, disp2, bk2 = await _drive_workflow(
        store2,
        by_label,
        default=_generic_writes,
        journal_source=src1,
        progress_path=p["progress"],
    )
    assert out2.result["ok"] is False
    assert out2.result["review_rounds"] == 2
    assert out2.result["reunderwrite_pause"]["draft_sha256"] == sha(v2_paused)
    assert "初筛成稿" not in [str(c["description"]) for c in disp2.calls]
    src2 = f".agents/threads/short-1/workflows/{drv2.wf_task_id}"

    # Run 3: 修订 1 succeeds, 复审 1 times out -> pause point still retained
    rev1_mode = "ok"
    rereview1_mode = "timeout"
    out3, drv3, disp3, bk3 = await _drive_workflow(
        dict(bk2.writes),
        by_label,
        default=_generic_writes,
        journal_source=src2,
        progress_path=p["progress"],
    )
    assert out3.result["ok"] is False
    assert out3.result["review_rounds"] == 2
    assert out3.result["reunderwrite_pause"]["draft_sha256"] == sha(v2_paused)
    dispatched3 = [str(c["description"]) for c in disp3.calls]
    assert "初筛成稿" not in dispatched3 and "审稿" not in dispatched3
    assert sha(v2_paused) in rev1_prompts[-1]
    assert "原赔率项 P" in rev1_prompts[-1] and "原非赔率项 Q" in rev1_prompts[-1]
    src3 = f".agents/threads/short-1/workflows/{drv3.wf_task_id}"

    # Run 4: replays 修订 1 & 语言审查 2, runs only 复审 1 (round 3 pass) and finishes cleanly
    rereview1_mode = "pass"
    out4, drv4, disp4, bk4 = await _drive_workflow(
        dict(bk3.writes),
        by_label,
        default=_generic_writes,
        journal_source=src3,
        progress_path=p["progress"],
    )
    assert out4.status == "completed", out4.error
    assert out4.result["ok"] is True, out4.result["incomplete"]
    assert out4.result["review_rounds"] == 3
    assert "reunderwrite_pause" not in out4.result
    dispatched4 = [str(c["description"]) for c in disp4.calls]
    for cached in ("初筛成稿", "语言审查 1", "审稿", "修订 1", "语言审查 2"):
        assert cached not in dispatched4, f"{cached} must replay on Run 4"
    assert "复审 1" in dispatched4
    assert "终稿审稿" not in dispatched4
    assert _journal_entry_of(bk4, drv4, "复审_1")["draft_sha256"] == sha(v3_l2)


@pytest.mark.asyncio
async def test_rereview_block_and_unreviewed_draft_at_round2_run_lang2_before_round3_review() -> None:
    """Codex medium & Grok suspect:
    - Case A (Codex medium): 复审 1 returns block -> Run 1 records `blocked`; after
      editing the draft, Run 2 runs 语言审查 2 BEFORE fresh round-3 审稿 so the pass
      review binds the final on-disk draft hash (no post-review draft edit).
    - Case B (Grok suspect): at review_rounds=2 without prior `blocked`, when the
      on-disk draft has no matching review record (e.g. external edit / pre-journal
      write), Run 2 still runs 语言审查 2 BEFORE fresh round-3 审稿."""
    from tests.unit.dalton.test_check_done import (
        DEFAULT_IC_DRAFT,
        DEFAULT_IC_PROPOSAL,
        DEFAULT_IC_QUESTIONS,
    )

    p, base = _ic_resume_fixture()
    v1 = DEFAULT_IC_DRAFT + "\nblk-v1\n"
    v2 = DEFAULT_IC_DRAFT + "\nblk-v2\n"
    v2_edited = DEFAULT_IC_DRAFT + "\nblk-v2-edited\n"
    v3_draft = DEFAULT_IC_DRAFT + "\nblk-v3-draft\n"
    v3_l2 = DEFAULT_IC_DRAFT + "\nblk-v3-lang2\n"
    sha = _sha256
    items_revise = [{"check": n, "result": "revise" if n == 5 else "pass", "reason": "ok"} for n in range(1, 10)]
    items_pass = [{"check": n, "result": "pass", "reason": "ok"} for n in range(1, 10)]

    phase_two = False

    def _draft_handler(_prompt: str, _bk: Any) -> Writes:
        body = v3_draft if phase_two else v1
        return Writes(
            _ok({"files": [p["draft"], p["q"], p["uw"]], "summary": "draft", "sha256": sha(body), "underwriting_version": 1}),
            {p["draft"]: body, p["q"]: DEFAULT_IC_QUESTIONS},
        )

    def _lang1_handler(_prompt: str, bk: Any) -> Writes:
        cur = bk.files[p["draft"]]
        return Writes(_ok({"files": [p["draft"]], "summary": "l1", "sha256": sha(cur)}), {p["draft"]: cur})

    def _review_handler(_prompt: str, _bk: Any) -> Immediate:
        if phase_two:
            return Immediate(
                _ok({"files": [p["draft"], p["q"], p["uw"]], "verdict": "pass", "summary": "r3 pass", "must_fix": [], "items": items_pass})
            )
        return Immediate(
            _ok({"files": [p["draft"], p["q"], p["uw"]], "verdict": "revise", "summary": "r1", "must_fix": ["项 A"], "items": items_revise})
        )

    by_label = {
        **base,
        "初筛成稿": _draft_handler,
        "语言审查 1": _lang1_handler,
        "审稿": _review_handler,
        "修订 1": Writes(
            _ok({"files": [p["draft"], p["q"], p["uw"], p["proposal"]], "summary": "f1", "sha256": sha(v2), "needs_reunderwrite": False, "underwriting_version": 1}),
            {p["draft"]: v2, p["q"]: DEFAULT_IC_QUESTIONS, p["proposal"]: DEFAULT_IC_PROPOSAL},
        ),
        "复审 1": Immediate(
            _ok({"files": [p["draft"], p["q"], p["uw"]], "verdict": "block", "summary": "复审发现硬伤", "must_fix": ["重修数据"], "items": items_revise})
        ),
        "语言审查 2": Writes(_ok({"files": [p["draft"]], "summary": "l2 edited", "sha256": sha(v3_l2)}), {p["draft"]: v3_l2}),
        "笔记语言审查": Immediate(_ok({"files": [p["bg"]], "summary": "ok"})),
    }

    # --- Case A: 复审 1 block -> edit draft -> resume ---
    out1, drv1, _disp1, bk1 = await _drive_workflow(
        {p["uw"]: "已保存 thesis 版本 1\n赔率摘要 v1\n"},
        by_label,
        default=_generic_writes,
        progress_path=p["progress"],
    )
    assert out1.result["ok"] is False
    assert "复审发现硬伤" in out1.result["blocked"]
    assert out1.result["review_rounds"] == 2
    src1 = f".agents/threads/short-1/workflows/{drv1.wf_task_id}"

    store2 = dict(bk1.writes)
    store2[p["draft"]] = v2_edited
    phase_two = True
    out2, drv2, disp2, bk2 = await _drive_workflow(
        store2,
        by_label,
        default=_generic_writes,
        journal_source=src1,
        progress_path=p["progress"],
    )
    assert out2.status == "completed", out2.error
    assert out2.result["ok"] is True, out2.result["incomplete"]
    assert out2.result["review_rounds"] == 3
    dispatched2 = [str(c["description"]) for c in disp2.calls]
    assert dispatched2.index("语言审查 2") < dispatched2.index("审稿")
    assert "终稿审稿" not in dispatched2
    final_disk_sha = sha(bk2.writes[p["draft"]])
    assert final_disk_sha == sha(v3_l2)
    assert _journal_entry_of(bk2, drv2, "审稿")["draft_sha256"] == final_disk_sha

    # --- Case B: review_rounds=2 without prior blocked, unreviewed draft on disk ---
    phase_two = False
    by_label_b = {
        **by_label,
        "复审 1": Immediate(
            _ok({"files": [p["draft"], p["q"], p["uw"]], "verdict": "revise", "summary": "r2", "must_fix": ["项 B"], "items": items_revise})
        ),
        "修订 2": Fail("crashed after writing unrecorded draft"),
    }
    out_b1, drv_b1, _disp_b1, bk_b1 = await _drive_workflow(
        {p["uw"]: "已保存 thesis 版本 1\n赔率摘要 v1\n"},
        by_label_b,
        default=_generic_writes,
        progress_path=p["progress"],
    )
    assert out_b1.result["ok"] is False
    assert "blocked" not in out_b1.result
    assert out_b1.result["review_rounds"] == 2
    src_b1 = f".agents/threads/short-1/workflows/{drv_b1.wf_task_id}"

    store_b2 = dict(bk_b1.writes)
    store_b2[p["draft"]] = v2_edited  # unreviewed bytes on disk (outside journal)
    phase_two = True
    out_b2, drv_b2, disp_b2, bk_b2 = await _drive_workflow(
        store_b2,
        by_label_b,
        default=_generic_writes,
        journal_source=src_b1,
        progress_path=p["progress"],
    )
    assert out_b2.status == "completed", out_b2.error
    assert out_b2.result["ok"] is True, out_b2.result["incomplete"]
    assert out_b2.result["review_rounds"] == 3
    dispatched_b2 = [str(c["description"]) for c in disp_b2.calls]
    assert dispatched_b2.index("语言审查 2") < dispatched_b2.index("审稿")
    assert "终稿审稿" not in dispatched_b2
    final_disk_sha_b = sha(bk_b2.writes[p["draft"]])
    assert final_disk_sha_b == sha(v3_l2)
    assert _journal_entry_of(bk_b2, drv_b2, "审稿")["draft_sha256"] == final_disk_sha_b
