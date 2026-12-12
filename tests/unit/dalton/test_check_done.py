"""`dalton_check_done`: each gap class comes back as its own missing item, and
a satisfied contract reports done.

The filesystem seam is a spec'd ``SandboxBackend`` and the database seams are
spec'd ``AsyncConnection``/``AsyncCursor`` (create_autospec), so a renamed
backend method or a changed query shape fails these tests rather than
silently passing. Verdict rows carry the REAL ``dalton_verdicts`` columns
(``word``, ``trigger_kind``, ...) exactly as ``_serialize_row`` emits them.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from fnmatch import fnmatch
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import psycopg
import pytest

from harness.agent.backends.sandbox import SandboxBackend
# coverage.models must load before database.coverage: that order initializes
# the src.dalton.coverage package first and sidesteps its import cycle
# (service.py reads attributes off the partially-initialized db module).
from src.dalton.coverage.models import validate_earnings_calendar_ledger as _REAL_VALIDATE_LEDGER
from src.dalton.auth import (
    resolve_caller_home_workspace_id as _REAL_RESOLVE_HOME,
)
from src.dalton.database.coverage import (
    get_earnings_calendar_mirror as _REAL_GET_MIRROR,
)
from src.dalton.database.knowledge import (
    latest_valid_version as _REAL_LATEST_VALID_VERSION,
)
from src.dalton.database.publications import (
    list_pending_for_workspace as _REAL_LIST_PENDING,
)
from src.dalton.database.verdicts import (
    get_verdict_for_execution as _REAL_GET_VERDICT_FOR_EXECUTION,
    list_verdicts as _REAL_LIST_VERDICTS,
)
from src.dalton.database.watch import get_signal_by_key as _REAL_GET_SIGNAL
from src.dalton.tools import check_done_tools
from src.dalton.tools.check_done_tools import run_check_done

WS = "ws-1"
PARAMS = {"ticker": "META", "workspace_dir": ".", "as_of": "2026-10-23"}

DRAFT = "drafts/2026-10-23-initial-coverage.md"
# A journal carrying a reviewer `pass` — the evidence the review stage reads.
JOURNAL_PASS = ".agents/threads/short-1/workflows/task-run-1/journal/审稿.json"


def _draft_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _nine_items(result: str = "pass") -> list[dict]:
    """A reviewer reply's items: checks 1–9 each present (the shared contract
    the driver, the workflows and check_done all enforce)."""
    return [{"check": n, "result": result, "reason": "ok"} for n in range(1, 10)]


def _with_full_language_sidecars(files: dict[str, str]) -> dict[str, str]:
    """Give every reviewable .md in a healthy-run fixture its two-round sidecar
    — the deterministic workspace scan checks them all, not just the draft."""
    from src.dalton.publish.language import is_reviewable_deliverable

    for path, text in list(files.items()):
        if is_reviewable_deliverable(path) and f"{path}.language.json" not in files:
            files[f"{path}.language.json"] = _language_json(text)
    return files


def _language_json(draft_text: str, *, round2_sha: str | None = None) -> str:
    """A healthy two-round check_language sidecar for ``draft_text``: round 2
    reviewed the current text (round 1 an older one)."""
    return json.dumps(
        {
            "draft": "drafts/x.md",
            "rounds": [
                {
                    "round": 1,
                    "draft_sha256": _draft_hash("初稿\n" + draft_text[:20]),
                    "model": "test-review-model",
                    "generated_at": "2026-10-23T00:00:00Z",
                    "issues": [],
                    "dropped_quotes": 0,
                },
                {
                    "round": 2,
                    "draft_sha256": round2_sha or _draft_hash(draft_text),
                    "model": "test-review-model",
                    "generated_at": "2026-10-23T01:00:00Z",
                    "issues": [],
                    "dropped_quotes": 0,
                },
            ],
        },
        ensure_ascii=False,
    )


def _make_backend(
    files: dict[str, str],
    *,
    validator_exit: int = 0,
    mtimes: dict[str, int] | None = None,
    read_error: bool = False,
    execute_error: bool = False,
    read_none_paths: frozenset[str] | set[str] = frozenset(),
    scan_rc: int = 0,
    realpaths: dict[str, str] | None = None,
) -> Any:
    """A spec'd sandbox backend serving ``files`` and scripted commands.

    ``wc -c`` answers sizes from the file table, ``stat -c %Y`` mtimes from
    ``mtimes`` (defaulting to now), the existence probe prints the tool's
    PRESENT/ABSENT marker; every other command carries the validator
    verdict, so a contract command's exit code is the one knob a test needs.
    ``read_error``/``execute_error`` model a dead sandbox: reads raise and
    commands fail without the probe marker (the real backend converts both
    to exit code 1 with an error string, never a marker). Reads answer None
    for paths in ``read_none_paths`` and for EMPTY files, exactly as the
    real read layer does (empty file and UTF-8 decode failure both read as
    None, not as an exception). ``realpaths`` maps a workspace-relative path
    to its ``realpath -e`` resolution (a symlink's target); the empty string
    means the resolution fails (rc 1), and unmapped paths resolve inside the
    fake workspace root like ordinary files.
    """
    backend = create_autospec(SandboxBackend, instance=True)
    now = int(time.time())
    mtimes = mtimes or {}
    realpaths = realpaths or {}
    fake_root = "/fake-ws"

    async def _aread_text(path: str) -> str | None:
        if read_error:
            raise RuntimeError("sandbox unreachable")
        if path in read_none_paths:
            return None  # decode failure: the real read layer answers None
        return files.get(path) or None

    async def _aglob_paths(pattern: str, path: str = ".") -> list[str]:
        return [key for key in files if fnmatch(key, pattern)]

    async def _aexecute(command: str, *, timeout: int | None = None) -> Any:
        class _Response:
            def __init__(self, output: str, exit_code: int) -> None:
                self.output = output
                self.exit_code = exit_code

        if execute_error:
            raise RuntimeError("sandbox unreachable")
        # Real commands may carry the cd-into-workspace prefix; a fake that
        # ignored it would mis-answer every probe (the round-4 lesson).
        body = command
        marker = " && "
        if body.startswith("cd ") and marker in body:
            body = body.split(marker, 1)[1]
        if body.startswith("realpath -- "):
            target = body.removeprefix("realpath -- ").strip().strip("'\"")
            if target == ".":
                return _Response(fake_root, 0)
            if target in realpaths:
                resolved = realpaths[target]
                if not resolved:
                    return _Response("", 1)  # resolution fails (missing target)
                return _Response(resolved, 0)
            return _Response(f"{fake_root}/{target}", 0)
        if body.startswith("wc -c"):
            path = body.removeprefix("wc -c < ").strip().strip("'\"")
            content = files.get(path)
            if content is None:
                return _Response("", 1)
            return _Response(str(len(content.encode("utf-8"))), 0)
        if body.startswith("stat -c %Y"):
            path = body.removeprefix("stat -c %Y ").strip().strip("'\"")
            if path not in files:
                return _Response("", 1)
            return _Response(str(mtimes.get(path, now)), 0)
        if body.startswith("{ test -d "):
            # The scan-root existence probe: one of two markers whenever the
            # shell ran, so a dead executor prints neither.
            root = body.split("test -d ", 1)[1].split(" ", 1)[0]
            present = any(p == root or p.startswith(root + "/") for p in files)
            marker = f"__DALTON_DIR_{root}" if present else "__DALTON_DIR_NONE"
            return _Response(marker, 0)
        if body.startswith("{ find "):
            # The language-review manifest scan over the roots the probe found
            # (rc override simulates an unreadable directory).
            roots = body.removeprefix("{ find ").split(" -type", 1)[0].split()
            listed = sorted(
                p
                for p in files
                if p.split("/")[0] in roots and p.endswith(".md")
            )
            return _Response(
                "\n".join(listed) + f"\n__DALTON_SCAN_RC__={scan_rc}", 0
            )
        if "test -e " in body:
            path = body.split("test -e ", 1)[1].split(" &&", 1)[0].strip().strip("'\"")
            found = check_done_tools._PROBE_PRESENT if path in files else check_done_tools._PROBE_ABSENT
            return _Response(found, 0)
        return _Response("stub validator output", validator_exit)

    backend.aread_text.side_effect = _aread_text
    backend.aglob_paths.side_effect = _aglob_paths
    backend.aexecute.side_effect = _aexecute
    return backend


DEFAULT_START_EPOCH = int(datetime(2026, 10, 23, 14, 0, tzinfo=timezone.utc).timestamp())


def _patch_knowledge(
    monkeypatch: pytest.MonkeyPatch,
    docs: list[str],
    *,
    start_epochs: dict[str, int | None] | None = None,
    thread_start_epoch: int | None = DEFAULT_START_EPOCH,
    thesis_doc: dict[str, Any] | None = None,
    thesis_version_no: int = 1,
    thesis_missing: bool = False,
    thesis_source: str = "tool",
    thesis_created_at: datetime | None = None,
    doc_timestamps: dict[str, datetime | int | float] | None = None,
) -> None:
    """Patch the version query: ``docs`` are the ones with a tool version.

    The connection and cursor are spec'd against psycopg's real async types;
    the rows are (doc_key,) tuples, the shape the query fetches. Single-row
    start-epoch lookups answer strictly by the bound ``run_id`` / ``thread_id``
    parameter value (never by SQL text). When ``doc_timestamps`` is supplied,
    ``_fetchall`` filters ``docs`` by ``created_at >= since`` against the bound
    ``since`` parameter passed to ``cursor.execute``."""
    epochs_by_id: dict[str, int | None] = {"short-1": thread_start_epoch}
    if start_epochs is not None:
        epochs_by_id.update(start_epochs)

    cursor = create_autospec(psycopg.AsyncCursor, instance=True)
    last_id: dict[str, str | None] = {"value": None}
    last_since: dict[str, datetime | None] = {"value": None}

    def _to_utc_dt(val: datetime | int | float) -> datetime:
        if isinstance(val, datetime):
            return val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
        return datetime.fromtimestamp(float(val), tz=timezone.utc)

    async def _execute(_query: Any = "", params: Any = None, **_kwargs: Any) -> None:
        if (
            isinstance(params, (tuple, list))
            and len(params) == 1
            and isinstance(params[0], str)
        ):
            last_id["value"] = params[0]
            last_since["value"] = None
        elif (
            isinstance(params, (tuple, list))
            and len(params) == 3
            and isinstance(params[2], datetime)
        ):
            last_id["value"] = None
            last_since["value"] = params[2]
        else:
            last_id["value"] = None
            last_since["value"] = None

    async def _fetchall() -> list[tuple[str]]:
        since_dt = last_since["value"]
        if doc_timestamps is not None and since_dt is not None:
            return [
                (doc,)
                for doc in docs
                if doc in doc_timestamps and _to_utc_dt(doc_timestamps[doc]) >= since_dt
            ]
        return [(doc,) for doc in docs]

    async def _fetchone() -> tuple[int] | None:
        key = last_id["value"]
        if key is None:
            return None
        epoch = epochs_by_id.get(key)
        return (epoch,) if epoch is not None else None

    cursor.execute.side_effect = _execute
    cursor.fetchall.side_effect = _fetchall
    cursor.fetchone.side_effect = _fetchone

    # The tool enters the cursor as an async context manager, exactly as it
    # would a real one; the autospec instance carries the dunder mocks.
    cursor.__aenter__.return_value = cursor

    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.cursor.return_value = cursor

    @asynccontextmanager
    async def _get_db_connection() -> Any:
        yield conn

    monkeypatch.setattr(check_done_tools, "get_db_connection", _get_db_connection)
    if "thesis" in docs or thesis_doc is not None:
        from src.dalton.database import knowledge as db_knowledge

        default_thesis = (
            thesis_doc
            if thesis_doc is not None
            else {
                "schema_version": 2,
                "house_view": {"stance": "neutral", "conviction": "low"},
                "underwriting": {
                    "scenario_version": 1,
                    "anchor": {"price": 100.0, "price_at": "2026-10-23", "currency": "USD"},
                },
            }
        )
        monkeypatch.setattr(
            db_knowledge,
            "latest_valid_version",
            create_autospec(
                _REAL_LATEST_VALID_VERSION,
                return_value=(
                    None
                    if thesis_missing
                    else {
                        "version_no": thesis_version_no,
                        "source": thesis_source,
                        "schema_valid": True,
                        "created_at": thesis_created_at or datetime.now(timezone.utc),
                        "content": default_thesis,
                    }
                ),
            ),
        )


def _patch_knowledge_error(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def _get_db_connection() -> Any:
        raise RuntimeError("pool exhausted")
        yield  # pragma: no cover

    monkeypatch.setattr(check_done_tools, "get_db_connection", _get_db_connection)


def _patch_knowledge_capture(
    monkeypatch: pytest.MonkeyPatch, docs: list[str]
) -> dict[str, Any]:
    """``_patch_knowledge`` that records the args the version query ran with —
    ``(workspace_id, docs, since)`` — so a test can pin the freshness window
    itself (audit #20's whole point)."""
    captured: dict[str, Any] = {}
    cursor = create_autospec(psycopg.AsyncCursor, instance=True)

    async def _execute(_query: Any, args: Any = None, **_kwargs: Any) -> None:
        captured["args"] = args

    async def _fetchall() -> list[tuple[str]]:
        return [(doc,) for doc in docs]

    cursor.execute.side_effect = _execute
    cursor.fetchall.side_effect = _fetchall
    cursor.__aenter__.return_value = cursor
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.cursor.return_value = cursor

    @asynccontextmanager
    async def _get_db_connection() -> Any:
        yield conn

    monkeypatch.setattr(check_done_tools, "get_db_connection", _get_db_connection)
    return captured


def _verdict_row(
    word: str,
    trigger_kind: str = "manual",
    *,
    run_id: str | None = None,
    conversation_thread_id: str | None = None,
    payoff: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One row exactly as ``verdicts._serialize_row`` emits it (real columns).

    ``payoff`` lands inside ``payload.payoff_assessment``; omitted leaves the
    legacy payload shape (rows written before the field existed)."""
    return {
        "verdict_id": "VD-20261023-01",
        "user_id": "user-1",
        "workspace_id": WS,
        "verdict_at": "2026-10-23T10:00:00+00:00",
        "word": word,
        "trigger_kind": trigger_kind,
        "trigger_ref": None,
        "progress": None,
        "next_due": None,
        "payload": {"payoff_assessment": payoff} if payoff is not None else {},
        "conversation_thread_id": conversation_thread_id,
        "run_id": run_id,
        "automation_execution_id": None,
        "origin_type": None,
        "created_at": "2026-10-23T10:00:00+00:00",
    }


def _patch_verdicts(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, Any]] | None = None,
    error: Exception | None = None,
) -> None:
    from src.dalton.database import verdicts as verdicts_db

    # A spec'd stand-in for the real query function, its side effect carrying
    # the real row shape (or the error arm). The spec source was captured at
    # test-module import — a second patch in one test must not spec the first.
    listed = create_autospec(_REAL_LIST_VERDICTS)

    async def _rows(workspace_id: str, limit: int = 60, since: Any = None):
        if error is not None:
            raise error
        return rows or []

    listed.side_effect = _rows
    monkeypatch.setattr(verdicts_db, "list_verdicts", listed)

    by_execution = create_autospec(_REAL_GET_VERDICT_FOR_EXECUTION)

    async def _for_execution(
        *,
        automation_execution_id: str | None = None,
        thread_id: str | None = None,
        run_id: str | None = None,
        workspace_id: str | None = None,
        trigger_kind: str | None = None,
    ) -> dict[str, Any] | None:
        if error is not None:
            raise error
        if not run_id:
            return None
        for row in rows or []:
            if row.get("run_id") != run_id:
                continue
            # The real query pins the row to the named workspace and trigger
            # kind; a verdict the run wrote into a different workspace or
            # under another trigger never answers it.
            if workspace_id and row.get("workspace_id") not in (None, workspace_id):
                continue
            if trigger_kind and row.get("trigger_kind") != trigger_kind:
                continue
            return row
        return None

    by_execution.side_effect = _for_execution
    monkeypatch.setattr(verdicts_db, "get_verdict_for_execution", by_execution)


IC_DOCS = ["company", "thesis", "debate", "drivers", "management", "agenda"]


DEFAULT_IC_QUESTIONS = (
    "# 初次覆盖 12 问工作底稿\n\n"
    + "\n".join(f"## Q{i}. 问题 {i}\n- 当前判断：有判断。\n" for i in range(1, 13))
    + "底稿内容" * 80
)
DEFAULT_IC_DRAFT = (
    "# 初筛\n\n"
    "## 摘要\n摘要判断。\n\n"
    "## 公司与商业模式\n商业模式。\n\n"
    "## 核心投资逻辑与主要分歧\n分歧分析。\n\n"
    "## 估值与赔率\n估值赔率。\n\n"
    "## 风险\n风险机制。\n\n"
    "## 管理层与资本配置\n管理层。\n\n"
    "## 研究议程与跟踪\n跟踪议程。\n\n"
    "## 引用\n[引用1]: evidence:E-20261023-01 （法定财报｜Meta｜10-K｜2026-02-01｜id）\n"
    + "内容" * 300
)


DEFAULT_IC_PROPOSAL = json.dumps(
    {
        "company": [{"op": "append", "value": "x" * 40}],
        "thesis": [
            {
                "op": "create",
                "value": {
                    "house_view": {"stance": "neutral", "conviction": "low"},
                    "underwriting": {"scenario_version": 1},
                },
            }
        ],
    },
    ensure_ascii=False,
)
DEFAULT_IC_UNDERWRITING_SUMMARY = (
    "已保存 thesis 版本 1\n"
    "赔率计算摘要（立场：中性，期限：18 个月）：\n"
    "- 三情景价格区间（当前 100.00 USD）：悲观 75–85 / 基准 95–105 / 乐观 120–130\n"
)


def _full_files(
    *,
    draft: str = DEFAULT_IC_DRAFT,
    audit_hash: str | None = None,
    with_review_pass: bool = True,
) -> dict[str, str]:
    """Every artifact initial-coverage's contract declares, in healthy shape."""
    files = {
        "drafts/2026-10-23-background.md": "背景" * 200,
        "research/2026-10-23-ic/industry.md": "行业" * 200,
        "research/2026-10-23-ic/lenses.json": json.dumps({"lenses": ["l" * 20] * 3}),
        "drafts/2026-10-23-lenses.md": "镜头" * 200,
        "research/2026-10-23-ic/valuation.md": "估值" * 200,
        "research/2026-10-23-ic/comps.xlsx": "x" * 1200,
        "research/2026-10-23-ic/bullbear-quick.md": "多空" * 200,
        "research/2026-10-23-ic/questions.md": DEFAULT_IC_QUESTIONS,
        "research/2026-10-23-ic/knowledge-proposal.json": DEFAULT_IC_PROPOSAL,
        "research/2026-10-23-ic/underwriting-summary.md": DEFAULT_IC_UNDERWRITING_SUMMARY,
        DRAFT: draft,
    }
    digest = audit_hash or _draft_hash(draft)
    files["drafts/2026-10-23-initial-coverage.audit.md"] = (
        "# 数字核验报告\n- **草稿哈希**：`" + digest[:16] + "…`\n"
    )
    files[f"{DRAFT}.language.json"] = _language_json(draft)
    _with_full_language_sidecars(files)
    if with_review_pass:
        # Run-scoped review evidence: the run's status.json names the
        # workflow, and its journal's LAST review record is a pass whose
        # caller-bound draft_sha256 (the driver hashed the draft named by the
        # dispatch's reviewDraft opt; the model never echoes a hash) matches
        # the draft above — hash computed here, the record carries it.
        files[".agents/threads/short-1/workflows/task-run-1/status.json"] = json.dumps(
            {"run_id": "task-run-1", "name": "initial-coverage", "status": "completed", "updated_at": 1.0}
        )
        files[JOURNAL_PASS] = json.dumps(
            {
                "label": "审稿",
                "dispatches": [
                    {
                        "label": "审稿",
                        "status": "ok",
                        "seq": 7,
                        "recorded_at": 2.0,
                        "draft_sha256": _draft_hash(draft),
                        "result": {
                            "verdict": "pass",
                            "summary": "通过",
                            "items": _nine_items(),
                            "must_fix": [],
                        },
                    }
                ],
            },
            ensure_ascii=False,
        )
    return files


@pytest.mark.asyncio
async def test_all_satisfied_reports_done(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(_full_files()),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert result["done"], result
    assert result["missing"] == []


@pytest.mark.asyncio
async def test_initial_coverage_missing_single_track_sections_and_inline_q_headings_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad_draft = (
        "# 初筛\n\n"
        "## 公司与商业模式\n商业模式放在了第一个二级标题。\n\n"
        + "\n".join(f"### Q{i}. 第 {i} 题标题？\n不该出现在正文。\n" for i in range(1, 7))
        + "\n## 摘要\n摘要判断放在后面。\n\n"
        "## 引用\n[引用1]: evidence:E-20261023-01 （法定财报｜Meta｜10-K｜2026-02-01｜id）\n"
        + "内容" * 300
    )
    files = _full_files(draft=bad_draft)
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"]
    assert any(
        "12 问逐条写进了正文" in item and "不得逐条列 Q1–Q12" in item
        for item in result["missing"]
    )
    assert any(
        "第一个二级标题必须是摘要" in item
        for item in result["missing"]
    )


@pytest.mark.asyncio
async def test_initial_coverage_questions_md_missing_q_numbers_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = _full_files()
    incomplete_q = (
        "# 初次覆盖 12 问工作底稿\n\n"
        + "\n".join(f"## Q{i}. 问题 {i}\n- 当前判断：有判断。\n" for i in range(1, 11))
        + "底稿内容" * 80
    )
    files["research/2026-10-23-ic/questions.md"] = incomplete_q
    files["research/2026-10-23-ic/questions.md.language.json"] = _language_json(
        incomplete_q
    )
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"]
    assert any(
        "questions.md" in item and "Q11" in item and "Q12" in item
        for item in result["missing"]
    )


@pytest.mark.asyncio
async def test_initial_coverage_legacy_in_flight_draft_passes_under_old_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_draft = (
        "# 初筛\n\n"
        "## 核心判断（≤3 句）\n旧版核心判断。\n\n"
        "## 一、12 问初筛\n"
        + "\n".join(f"### Q{i}. 问题 {i}\n- 当前判断：有判断。\n" for i in range(1, 13))
        + "\n## 二、业务与行业\n业务。\n"
        "## 三、股价与估值\n估值。\n"
        "## 四、当前 debate\n分歧。\n"
        "## 五、叙事演绎与预期差\n预期差。\n"
        "## 六、财务镜头\n财务镜头。\n"
        "## 七、初始 thesis 草案\n支柱。\n"
        "## 八、研究议程\n议程。\n"
        "## 引用\n[引用1]: evidence:E-20261023-01 （法定财报｜Meta｜10-K｜2026-02-01｜id）\n"
        + "内容" * 300
    )
    files = _full_files(draft=legacy_draft)
    # In-flight legacy run did not have a separate questions.md or underwriting-summary.md file,
    # and the legacy draft already existed when this run started (recorded in 草稿探测.json).
    del files["research/2026-10-23-ic/questions.md"]
    del files["research/2026-10-23-ic/questions.md.language.json"]
    del files["research/2026-10-23-ic/underwriting-summary.md"]
    files[".agents/threads/short-1/workflows/task-run-1/journal/草稿探测.json"] = json.dumps(
        {
            "label": "草稿探测",
            "dispatches": [
                {
                    "label": "草稿探测",
                    "status": "pending",
                    "seq": 1,
                    "recorded_at": 1.0,
                },
                {
                    "label": "草稿探测",
                    "status": "ok",
                    "seq": 1,
                    "recorded_at": 1.5,
                    "result": {
                        "files": [f"./{DRAFT}"],
                        "draft_content": legacy_draft,
                    },
                },
            ],
        },
        ensure_ascii=False,
    )
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert result["done"], result
    assert result["missing"] == []

    # By contrast, a NEW run (where 草稿探测 recorded "absent" in its last
    # status=="ok" entry after the initial "pending" entry) whose writer outputs
    # a draft with "## 一、12 问初筛" is NOT exempted and is checked under the new rules.
    new_run_files = dict(files)
    new_run_files[".agents/threads/short-1/workflows/task-run-1/journal/草稿探测.json"] = json.dumps(
        {
            "label": "草稿探测",
            "dispatches": [
                {
                    "label": "草稿探测",
                    "status": "pending",
                    "seq": 1,
                    "recorded_at": 1.0,
                },
                {
                    "label": "草稿探测",
                    "status": "ok",
                    "seq": 1,
                    "recorded_at": 1.5,
                    "result": {
                        "files": [f"./{DRAFT}"],
                        "draft_content": "absent",
                    },
                },
            ],
        },
        ensure_ascii=False,
    )
    new_run_res = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(new_run_files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not new_run_res["done"]
    assert any("第一个二级标题必须是摘要" in item for item in new_run_res["missing"])
    assert any("12 问逐条写进了正文" in item for item in new_run_res["missing"])
    assert any("questions.md" in item for item in new_run_res["missing"])
    assert any("underwriting-summary.md" in item for item in new_run_res["missing"])


@pytest.mark.asyncio
async def test_initial_coverage_merged_chapters_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    merged_draft = (
        "# 初次覆盖报告\n\n"
        "## 一页摘要\n核心判断与三情景赔率小表。\n\n"
        "## 公司与商业模式\n业务与行业。\n\n"
        "## 核心投资逻辑与主要分歧\n分歧。\n\n"
        "## 估值与赔率\n估值。\n\n"
        "## 风险、管理层与资本配置\n风险与治理合并在一章。\n\n"
        "### 研究议程与跟踪\n跟踪议程放在三级标题下。\n\n"
        "## 引用\n[引用1]: evidence:E-20261023-01 （法定财报｜Meta｜10-K｜2026-02-01｜id）\n"
        + "内容" * 300
    )
    files = _full_files(draft=merged_draft)
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert result["done"], result["missing"]
    assert result["missing"] == []


@pytest.mark.asyncio
async def test_initial_coverage_summary_at_end_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    summary_last_draft = (
        "# 初次覆盖报告\n\n"
        "## 公司与商业模式\n业务与行业。\n\n"
        "## 核心投资逻辑与主要分歧\n分歧。\n\n"
        "## 估值与赔率\n估值。\n\n"
        "## 风险\n风险。\n\n"
        "## 管理层与资本配置\n治理。\n\n"
        "## 研究议程与跟踪\n议程。\n\n"
        "## 摘要\n摘要被放在了最后。\n\n"
        "## 引用\n[引用1]: evidence:E-20261023-01 （法定财报｜Meta｜10-K｜2026-02-01｜id）\n"
        + "内容" * 300
    )
    files = _full_files(draft=summary_last_draft)
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"]
    assert any("第一个二级标题必须是摘要" in item for item in result["missing"])

    # English "Summary" at the first H2 is also accepted.
    en_summary_draft = summary_last_draft.replace(
        "## 公司与商业模式\n", "## Summary\n一页摘要。\n\n## 公司与商业模式\n", 1
    )
    en_files = _full_files(draft=en_summary_draft)
    en_res = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(en_files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert en_res["done"], en_res["missing"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "q_lines",
    [
        "\n".join(f"**Q{i}.** 第 {i} 题的回答。" for i in range(1, 9)),
        "\n".join(f"- q{i}：第 {i} 题的回答。" for i in range(1, 8)),
        "\n".join(f"{i}. **q{i}.** 第 {i} 题的回答。" for i in range(1, 7)),
    ],
)
async def test_initial_coverage_rejects_bold_and_list_q1_to_q12_in_body(
    monkeypatch: pytest.MonkeyPatch,
    q_lines: str,
) -> None:
    body_with_q_list = (
        "# 初次覆盖报告\n\n"
        "## 摘要\n摘要。\n\n"
        + q_lines
        + "\n\n## 公司与商业模式\n业务。\n\n"
        "## 核心投资逻辑与主要分歧\n分歧。\n\n"
        "## 估值与赔率\n估值。\n\n"
        "## 风险\n风险。\n\n"
        "## 管理层与资本配置\n管理层。\n\n"
        "## 研究议程与跟踪\n议程。\n\n"
        "## 引用\n[引用1]: evidence:E-20261023-01 （法定财报｜Meta｜10-K｜2026-02-01｜id）\n"
        + "内容" * 300
    )
    files = _full_files(draft=body_with_q_list)
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"]
    assert any(
        "12 问逐条写进了正文" in item and "不得逐条列 Q1–Q12" in item
        for item in result["missing"]
    )


@pytest.mark.asyncio
async def test_initial_coverage_questions_md_accepts_bold_q_headings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = _full_files()
    bold_q_doc = (
        "# 初次覆盖 12 问工作底稿\n\n"
        + "\n".join(
            f"## {i}. **{'q' if i % 2 == 0 else 'Q'}{i}. 问题 {i}**\n- 当前判断：有判断。\n"
            for i in range(1, 13)
        )
        + "底稿内容" * 80
    )
    files["research/2026-10-23-ic/questions.md"] = bold_q_doc
    files["research/2026-10-23-ic/questions.md.language.json"] = _language_json(
        bold_q_doc
    )
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert result["done"], result["missing"]


@pytest.mark.asyncio
async def test_initial_coverage_underwriting_summary_verifies_saved_version_against_db_and_no_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_knowledge(monkeypatch, IC_DOCS, thesis_version_no=1)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    # 1) Uncommitted dry_run ("尚未保存" / "没有保存成功", missing "已保存 thesis 版本 N") -> rejected
    uncommitted_files = _full_files()
    uncommitted_files["research/2026-10-23-ic/underwriting-summary.md"] = (
        "赔率计算摘要（试写通过，尚未保存｜立场：中性）\n"
    )
    uncommitted_res = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(uncommitted_files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not uncommitted_res["done"]
    assert any("未记录正式保存的版本号" in item for item in uncommitted_res["missing"])

    # 2) DB has no valid thesis version -> rejected
    _patch_knowledge(monkeypatch, IC_DOCS, thesis_missing=True)
    no_db_res = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(_full_files()),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not no_db_res["done"]
    assert any("没有 `schema_valid=true` 的有效版本" in item for item in no_db_res["missing"])

    # 3) Version mismatch between underwriting-summary.md (version 1) and DB (version 2) -> rejected
    _patch_knowledge(monkeypatch, IC_DOCS, thesis_version_no=2)
    mismatch_res = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(_full_files()),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not mismatch_res["done"]
    assert any(
        "（版本 1）" in item and "（版本 2）不一致" in item
        for item in mismatch_res["missing"]
    )

    # 4) Summary self-reports no_view ("暂不表态，不计算赔率") while DB stance is "neutral" and underwriting is None -> rejected
    self_report_files = _full_files()
    self_report_files["research/2026-10-23-ic/underwriting-summary.md"] = (
        "已保存 thesis 版本 1；暂不表态，不计算赔率\n"
    )
    _patch_knowledge(
        monkeypatch,
        IC_DOCS,
        thesis_version_no=1,
        thesis_doc={
            "schema_version": 2,
            "house_view": {"stance": "neutral", "conviction": "low"},
            "underwriting": None,
        },
    )
    self_report_res = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(self_report_files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not self_report_res["done"]
    assert any("缺少非空的 `underwriting`" in item for item in self_report_res["missing"])

    # 5) DB version 1 has house_view.stance == "no_view" and underwriting is None -> accepted
    _patch_knowledge(
        monkeypatch,
        IC_DOCS,
        thesis_version_no=1,
        thesis_doc={
            "schema_version": 2,
            "house_view": {"stance": "no_view", "conviction": "low"},
            "underwriting": None,
        },
    )
    no_view_res = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(self_report_files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert no_view_res["done"], no_view_res["missing"]

    # 6) Version check compares ONLY version N on the first line against DB latest_valid_version
    #    (no timestamp or source check on thesis, and body lines after line 1 do not invalidate line 1)
    first_line_only_files = _full_files()
    first_line_only_files["research/2026-10-23-ic/underwriting-summary.md"] = (
        "已保存 thesis 版本 1\n"
        "赔率计算摘要：正文备忘提及（此前试写时尚未保存、不能写进正文，现已正式落库）。\n"
    )
    _patch_knowledge(
        monkeypatch,
        [d for d in IC_DOCS if d != "thesis"],
        thesis_version_no=1,
        thesis_source="init",
        thesis_created_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
        thesis_doc={
            "schema_version": 2,
            "house_view": {"stance": "neutral", "conviction": "low"},
            "underwriting": {
                "scenario_version": 1,
                "anchor": {"price": 100.0, "price_at": "2026-10-23", "currency": "USD"},
            },
        },
    )
    version_only_res = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(first_line_only_files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert version_only_res["done"], version_only_res["missing"]

    # 7) Resume chain walks {run}/resume.json (real driver directory paths) back to the
    #    initial run start (100), so dependency docs written during the pause (150) pass
    #    a since-filtering knowledge query when the resumed run starts at 200.
    resume_chain_files = _full_files()
    run1_dir = ".agents/threads/short-1/workflows/task-run-1"
    run2_dir = ".agents/threads/short-1/workflows/task-run-2"
    resume_chain_files[f"{run1_dir}/status.json"] = json.dumps(
        {"run_id": "task-run-1", "name": "initial-coverage", "status": "completed", "updated_at": 120.0}
    )
    resume_chain_files[f"{run1_dir}/journal/公司背景.json"] = json.dumps(
        {
            "label": "公司背景",
            "dispatches": [
                {
                    "label": "公司背景",
                    "status": "ok",
                    "seq": 1,
                    "recorded_at": 100.0,
                    "result": {"files": ["drafts/2026-10-23-background.md"]},
                }
            ],
        },
        ensure_ascii=False,
    )
    resume_chain_files[f"{run2_dir}/status.json"] = json.dumps(
        {"run_id": "task-run-2", "name": "initial-coverage", "status": "completed", "updated_at": 260.0}
    )
    resume_chain_files[f"{run2_dir}/resume.json"] = json.dumps(
        {
            "resumed_from": run1_dir,
            "claimed_at": 200.0,
            "tool_call_id": "call-resume-2",
            "task_id": "task-run-2",
        }
    )
    resume_chain_files[f"{run2_dir}/journal/审稿.json"] = json.dumps(
        {
            "label": "审稿",
            "dispatches": [
                {
                    "label": "审稿",
                    "status": "ok",
                    "seq": 7,
                    "recorded_at": 200.0,
                    "draft_sha256": _draft_hash(resume_chain_files[DRAFT]),
                    "result": {
                        "verdict": "pass",
                        "summary": "通过",
                        "items": _nine_items(),
                        "must_fix": [],
                    },
                }
            ],
        },
        ensure_ascii=False,
    )
    _patch_knowledge(
        monkeypatch,
        IC_DOCS,
        thesis_version_no=1,
        doc_timestamps={doc: 150.0 for doc in IC_DOCS},
    )
    _patch_verdicts(
        monkeypatch,
        [
            {
                **_verdict_row("NEW_THESIS"),
                "verdict_at": datetime.fromtimestamp(250.0, tz=timezone.utc),
            }
        ],
    )
    resumed_ok = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(resume_chain_files),
        workspace_id=WS,
        run_id="task-run-2",
        thread_id="short-1",
    )
    assert resumed_ok["done"] is True, resumed_ok["missing"]

    # Without resume.json, since=200 filters out the docs written at 150 -> fails
    no_resume_files = dict(resume_chain_files)
    del no_resume_files[f"{run2_dir}/resume.json"]
    no_resume_res = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(no_resume_files),
        workspace_id=WS,
        run_id="task-run-2",
        thread_id="short-1",
    )
    assert no_resume_res["done"] is False
    assert any("agenda" in m and "source=tool" in m for m in no_resume_res["missing"])


@pytest.mark.asyncio
async def test_initial_coverage_requires_thesis_underwriting_and_exempts_no_view_and_legacy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = _full_files()
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    # 1) New structure without underwriting (stance != no_view) -> rejected
    _patch_knowledge(
        monkeypatch,
        IC_DOCS,
        thesis_doc={
            "schema_version": 2,
            "house_view": {"stance": "neutral", "conviction": "low"},
            "underwriting": None,
        },
    )
    missing_uw_res = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not missing_uw_res["done"]
    assert any("underwriting" in item for item in missing_uw_res["missing"])

    # 2) New structure with stance == "no_view" and underwriting == None -> allowed by schema
    _patch_knowledge(
        monkeypatch,
        IC_DOCS,
        thesis_doc={
            "schema_version": 2,
            "house_view": {"stance": "no_view", "conviction": "low"},
            "underwriting": None,
        },
    )
    no_view_res = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert no_view_res["done"], no_view_res["missing"]

    # 3) Legacy in-flight draft (already on disk at run start) without underwriting -> exempted
    legacy_draft = (
        "# 初筛\n\n"
        "## 一、12 问初筛\n"
        + "\n".join(f"### Q{i}. 问题 {i}\n- 当前判断：有判断。\n" for i in range(1, 13))
        + "\n## 二、业务与行业\n业务。\n"
        "## 三、股价与估值\n估值。\n"
        "## 四、当前 debate\n分歧。\n"
        "## 五、叙事演绎与预期差\n预期差。\n"
        "## 六、财务镜头\n财务镜头。\n"
        "## 七、初始 thesis 草案\n支柱。\n"
        "## 八、研究议程\n议程。\n"
        "## 引用\n[引用1]: evidence:E-20261023-01 （法定财报｜Meta｜10-K｜2026-02-01｜id）\n"
        + "内容" * 300
    )
    legacy_files = _full_files(draft=legacy_draft)
    del legacy_files["research/2026-10-23-ic/questions.md"]
    del legacy_files["research/2026-10-23-ic/questions.md.language.json"]
    del legacy_files["research/2026-10-23-ic/underwriting-summary.md"]
    legacy_files[".agents/threads/short-1/workflows/task-run-1/journal/草稿探测.json"] = json.dumps(
        {
            "label": "草稿探测",
            "dispatches": [
                {
                    "label": "草稿探测",
                    "status": "pending",
                    "seq": 1,
                    "recorded_at": 1.0,
                },
                {
                    "label": "草稿探测",
                    "status": "ok",
                    "seq": 1,
                    "recorded_at": 1.5,
                    "result": {
                        "files": [f"./{DRAFT}"],
                        "draft_content": legacy_draft,
                    },
                },
            ],
        },
        ensure_ascii=False,
    )
    _patch_knowledge(
        monkeypatch,
        IC_DOCS,
        thesis_doc={
            "schema_version": 2,
            "house_view": {"stance": "neutral", "conviction": "low"},
            "underwriting": None,
        },
    )
    legacy_res = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(legacy_files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert legacy_res["done"], legacy_res["missing"]


@pytest.mark.asyncio
async def test_missing_artifact_is_reported_with_next_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = _full_files()
    del files["research/2026-10-23-ic/comps.xlsx"]
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
    )
    assert not result["done"]
    assert any("comps.xlsx" in item and "不存在" in item for item in result["missing"])


@pytest.mark.asyncio
async def test_failing_validator_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    files = _full_files(with_review_pass=False)
    files.update(
        {
            "research/2026-10-23-fc/facts.md": "<!-- FACTS-LEDGER v1 -->\n" + "底表" * 200,
            "research/2026-10-23-fc/questions.md": "问题" * 200,
            "research/2026-10-23-fc/ea.md": "A " * 200 + "\n<!-- 完成 -->",
            "research/2026-10-23-fc/eb.md": "B " * 200 + "\n<!-- 完成 -->",
            "research/2026-10-23-fc/ec.md": "C " * 200 + "\n<!-- 完成 -->",
            "research/2026-10-23-fc/ed.md": "D " * 200 + "\n<!-- 完成 -->",
            "model/META-model-v01.xlsx": "x" * 1200,
            "drafts/2026-10-23-memo.md": "# 备忘录\n" + "内容" * 400,
            "research/2026-10-23-fc/model-check.md": "审模型" * 100,
            "research/2026-10-23-fc/knowledge-revision.json": json.dumps(
                {"thesis": {"ops": [{"op": "set", "value": "x" * 40}]}}
            ),
            "drafts/2026-10-23-memo.audit.md": (
                "# 数字核验报告\n- **草稿哈希**：`"
                + _draft_hash("# 备忘录\n" + "内容" * 400)[:16]
                + "…`\n"
            ),
        }
    )
    _patch_knowledge(
        monkeypatch, ["company", "thesis", "debate", "drivers", "management", "models"]
    )
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="full-coverage",
        params=PARAMS,
        backend=_make_backend(files, validator_exit=1),
        workspace_id=WS,
    )
    assert not result["done"]
    assert any("校验未通过" in item for item in result["missing"])


@pytest.mark.asyncio
async def test_missing_knowledge_version_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_knowledge(monkeypatch, ["company", "thesis"])
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(_full_files()),
        workspace_id=WS,
    )
    assert not result["done"]
    assert any("debate" in item and "source=tool" in item for item in result["missing"])


@pytest.mark.asyncio
async def test_knowledge_query_failure_is_missing_not_a_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_knowledge_error(monkeypatch)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(_full_files()),
        workspace_id=WS,
    )
    assert not result["done"]
    assert any("知识层版本无法核对" in item and "请重试" in item for item in result["missing"])


# ------------------------------------------------- audit #20: the closing window
# The freshness window opens at the run's start (or the as_of day's start in
# America/New_York on the manual path) — never at UTC midnight, which dropped
# every version written before an Asia-morning UTC crossing.


@pytest.mark.asyncio
async def test_manual_as_of_window_is_eastern_day_and_keeps_evening_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """as_of=2026-10-23, checked at 08:30 UTC+8 (00:30 UTC on 10-24, so UTC
    "today" is already 10-24): the window opens at 2026-10-23 00:00
    America/New_York (04:00 UTC), and a version written on 10-23 evening
    (22:00 UTC+8 = 14:00 UTC) is still inside it."""
    captured = _patch_knowledge_capture(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(_full_files()),
        workspace_id=WS,
    )
    since = captured["args"][2]
    assert since == datetime(2026, 10, 23, 4, 0, tzinfo=timezone.utc)
    # The old floor — UTC midnight of the check's own day — would have been
    # 2026-10-24T00:00Z and dropped this version.
    evening_version = datetime(2026, 10, 23, 14, 0, tzinfo=timezone.utc)
    assert since <= evening_version


# ------------------------------------------------- as_of inherited from the run
# The launch path resolves as_of to a concrete trading day before the script
# runs; the closing check inherits that date from the run's args.json so the
# caller's original params (omitted as_of, or "latest") still find the run's
# artifacts.


def _with_run_args(files: dict[str, str], as_of: str = "2026-10-23") -> dict[str, str]:
    files[f".agents/threads/short-1/workflows/task-run-1/args.json"] = json.dumps(
        {"ticker": "META", "as_of": as_of}
    )
    return files


@pytest.mark.asyncio
async def test_check_done_inherits_the_runs_effective_as_of(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Omitted as_of at closing time: the run's args.json supplies the date
    the artifacts are keyed on — by run_id here, by the thread's latest
    same-name run without one."""
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    params = {"ticker": "META", "workspace_dir": "."}
    result = await run_check_done(
        workflow="initial-coverage",
        params=params,
        backend=_make_backend(_with_run_args(_full_files())),
        workspace_id=WS,
        run_id="task-run-1",
        thread_id="short-1",
    )
    assert not any("缺少必需参数" in item for item in result["missing"]), result["missing"]
    assert not any("产物文件不存在" in item for item in result["missing"]), result["missing"]
    assert result["done"], result["missing"]

    # Same inheritance through the thread's latest run when run_id is absent.
    result = await run_check_done(
        workflow="initial-coverage",
        params=params,
        backend=_make_backend(_with_run_args(_full_files())),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert result["done"], result["missing"]


@pytest.mark.asyncio
async def test_check_done_replaces_latest_with_the_runs_effective_as_of(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """params say as_of="latest" while the run ran on a concrete date: the
    check must look where the artifacts are, not under latest/."""
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params={"ticker": "META", "workspace_dir": ".", "as_of": "latest"},
        backend=_make_backend(_with_run_args(_full_files())),
        workspace_id=WS,
        run_id="task-run-1",
        thread_id="short-1",
    )
    assert result["done"], result["missing"]
    assert not any("latest" in item for item in result["missing"]), result["missing"]


@pytest.mark.asyncio
async def test_check_done_does_not_invent_a_date_without_a_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No run, no args.json: the missing-parameter report stays honest — the
    inheritance never recomputes a date, it only reads the run's record."""
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params={"ticker": "META", "workspace_dir": "."},
        backend=_make_backend(_full_files()),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"]
    assert any("缺少必需参数 'as_of'" in item for item in result["missing"])


@pytest.mark.asyncio
async def test_closing_window_starts_at_the_run_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run on the thread anchors the window at its first dispatch (the
    earliest journal recorded_at): versions written mid-run, after a
    UTC-midnight crossing, stay valid."""
    captured = _patch_knowledge_capture(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])
    files = _full_files()
    first_dispatch = datetime(2026, 10, 24, 2, 35, tzinfo=timezone.utc).timestamp()
    files[JOURNAL_PASS] = json.dumps(
        {
            "label": "审稿",
            "dispatches": [
                {
                    "label": "公司背景",
                    "status": "ok",
                    "seq": 1,
                    "recorded_at": first_dispatch,
                    "result": {"files": ["drafts/2026-10-23-background.md"]},
                },
                {
                    "label": "审稿",
                    "status": "ok",
                    "seq": 7,
                    "recorded_at": first_dispatch + 3600,
                    "result": {
                        "verdict": "pass",
                        "summary": "通过",
                        "draft_sha256": _draft_hash(files[DRAFT]),
                    },
                },
            ],
        },
        ensure_ascii=False,
    )

    await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    since = captured["args"][2]
    assert since == datetime(2026, 10, 24, 2, 35, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_verdict_query_failure_is_missing_not_a_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, error=RuntimeError("db down"))

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(_full_files()),
        workspace_id=WS,
    )
    assert not result["done"]
    assert any("verdict 无法核对" in item for item in result["missing"])


@pytest.mark.asyncio
async def test_verdict_matched_on_real_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The earnings-deep contract wants word in the five with trigger_kind=
    earnings — rows are matched on the real ``word``/``trigger_kind`` columns,
    so a row with the right word but the wrong trigger does not satisfy it."""
    _patch_verdicts(monkeypatch, [_verdict_row("NO_CHANGE", trigger_kind="manual")])
    files = {"drafts/2026-10-28-deep-FY26Q3.md": "深度" * 300}

    result = await run_check_done(
        workflow="earnings-deep-update",
        params={
            "ticker": "META",
            "quarter": "FY26Q3",
            "workspace_dir": ".",
            "release_date": "2026-10-28",
        },
        backend=_make_backend(files),
        workspace_id=WS,
    )
    assert not result["done"]
    assert any("verdict" in item for item in result["missing"])


@pytest.mark.asyncio
async def test_missing_review_pass_is_missing_not_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(_full_files(with_review_pass=False)),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"]
    assert any("审稿" in item and ("run 目录" in item or "审稿/复审记录" in item) for item in result["missing"])
    assert all("审稿" not in w for w in result["warnings"])


@pytest.mark.asyncio
async def test_stale_check_draft_hash_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    """full-coverage's check_draft is required: a sidecar holding the
    pre-revision hash is a missing item, not a warning."""
    draft = "# 备忘录（修订后）\n" + "内容" * 400
    files = {
        "research/2026-10-23-fc/facts.md": "<!-- FACTS-LEDGER v1 -->\n" + "底表" * 200,
        "research/2026-10-23-fc/questions.md": "问题" * 200,
        "research/2026-10-23-fc/ea.md": "A " * 200 + "\n<!-- 完成 -->",
        "research/2026-10-23-fc/eb.md": "B " * 200 + "\n<!-- 完成 -->",
        "research/2026-10-23-fc/ec.md": "C " * 200 + "\n<!-- 完成 -->",
        "research/2026-10-23-fc/ed.md": "D " * 200 + "\n<!-- 完成 -->",
        "model/META-model-v01.xlsx": "x" * 1200,
        "drafts/2026-10-23-memo.md": draft,
        "research/2026-10-23-fc/model-check.md": "审模型" * 100,
        "research/2026-10-23-fc/knowledge-revision.json": json.dumps(
            {"thesis": {"ops": [{"op": "set", "value": "x" * 40}]}}
        ),
        "drafts/2026-10-23-memo.audit.md": (
            "# 数字核验报告\n- **草稿哈希**：`"
            + _draft_hash("# 备忘录\n" + "内容" * 400)[:16]
            + "…`\n"
        ),
    }
    _patch_knowledge(
        monkeypatch, ["company", "thesis", "debate", "drivers", "management", "models"]
    )
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="full-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
    )
    assert not result["done"]
    assert any("旧草稿" in item for item in result["missing"])


@pytest.mark.asyncio
async def test_latest_anchor_uses_today_and_does_not_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``as_of="latest"`` (a topic run without a date) must not raise: paths
    render to the ``latest`` directory and the since-floor is the manual
    window's (no run, no thread start readable → the last 24 hours)."""
    files = {
        "research/latest-topic-ai-capex/plan.md": "规划" * 100,
        "research/latest-topic-ai-capex/primary.md": "一手" * 100,
        "research/latest-topic-ai-capex/cluster-c1.md": "簇" * 100,
        "research/latest-topic-ai-capex/cluster-c2.md": "簇" * 100,
        "research/latest-topic-ai-capex/cluster-c3.md": "簇" * 100,
        "research/latest-topic-ai-capex/internal-memory.md": "记忆" * 50,
        "research/latest-topic-ai-capex/guidepoint.md": "专家" * 50,
        "research/latest-topic-ai-capex/cross-check.md": "交叉验证 盲区检查完成",
        "drafts/latest-topic-ai-capex.md": "专题" * 300,
        "research/latest-topic-ai-capex/number-audit.md": "核验" * 50,
    }
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS", trigger_kind="agenda")])

    result = await run_check_done(
        workflow="topic-research",
        params={"topic": "AI capex", "slug": "ai-capex", "workspace_dir": ".", "as_of": "latest"},
        backend=_make_backend(files),
        workspace_id=None,
    )
    assert result["done"] is False  # knowledge unverified (no workspace) but no crash
    # The 24h fallback window starts exactly a day back, so its UTC date is
    # today's or yesterday's — never older.
    since_date = date.fromisoformat(result["checked"]["since"])
    today = date(*time.gmtime()[:3])
    assert today - timedelta(days=1) <= since_date <= today


@pytest.mark.asyncio
async def test_validator_params_are_shell_quoted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A param carrying ``$(touch x)`` must arrive as one quoted shell word —
    the validator re-runs in the sandbox, so an unquoted param executes."""
    from src.dalton.workflows.contracts import render_command

    rendered = render_command(
        "python tool.py --ticker {ticker}", {"ticker": "META$(touch x)"}
    )
    assert "'META$(touch x)'" in rendered

    # And the backend never sees an unquoted substitution when the tool runs.
    files = {"research/2026-10-23-flash-FY26Q3.md": "快讯" * 200}
    backend = _make_backend(files)
    _patch_verdicts(monkeypatch, [_verdict_row("NO_CHANGE", trigger_kind="earnings")])
    await run_check_done(
        workflow="dalton-earnings-flash",
        params={"ticker": "META", "quarter": "FY26Q3", "as_of": "2026-10-23"},
        backend=backend,
        workspace_id=WS,
    )
    for call in backend.aexecute.call_args_list:
        assert "$(touch" not in call.args[0]


@pytest.mark.asyncio
async def test_weekly_core_files_derive_from_screen_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The per-ticker core deliverables come off the screening result: a
    ticker in screen.json without its core file is a missing item."""
    files = {
        "dalton/research/weekly-2026-10-23/screen.json": json.dumps(
            {"core": [{"ticker": "META"}, {"ticker": "NFLX"}], "flagged": []}
        ),
        "dalton/research/weekly-2026-10-23/attribution.json": json.dumps({"rows": []}),
        "dalton/research/weekly-2026-10-23/core-META.md": " META " * 100,
        "dalton/drafts/2026-10-23-weekly.md": "周会" * 300,
    }

    result = await run_check_done(
        workflow="weekly-coverage-review",
        params={"home_dir": "dalton", "end": "2026-10-23", "coverage_path": "dalton/coverage.yaml"},
        backend=_make_backend(files),
        workspace_id=None,
    )
    assert not result["done"]
    assert any("core-NFLX.md" in item for item in result["missing"])
    assert not any("core-META.md" in item for item in result["missing"])


@pytest.mark.asyncio
async def test_internal_error_returns_structured_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whatever breaks inside, the tool answers {done:false, missing:[...]} —
    never an exception the model has to catch."""
    def _explode(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("contract loader exploded")

    monkeypatch.setattr(check_done_tools, "load_contract", _explode)
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(_full_files()),
        workspace_id=WS,
    )
    assert result["done"] is False
    assert any("无法核对" in item and "请重试" in item for item in result["missing"])


# ------------------------------------------------- round-3 invariants


@pytest.mark.asyncio
async def test_review_pass_from_another_run_does_not_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass recorded under a DIFFERENT workflow's run directory is not this
    run's review — the newest same-workflow run is the scope."""
    files = _full_files()
    # Rename the run's workflow marker so the pass sits in another workflow's
    # directory as far as discovery is concerned.
    files[".agents/threads/short-1/workflows/task-run-1/status.json"] = json.dumps(
        {"run_id": "task-run-1", "name": "some-other-workflow", "status": "completed", "updated_at": 1.0}
    )
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"]
    assert any("run 目录" in item and "审稿" in item for item in result["missing"])


@pytest.mark.asyncio
async def test_review_pass_hash_must_match_current_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recorded pass whose caller-bound draft_sha256 is the PRE-revision
    draft is a missing item: the review covered a draft that is no longer
    there."""
    files = _full_files(draft="# 初筛（修订后）\n" + "内容" * 400)
    # The journal still records the pre-revision draft's hash.
    files[JOURNAL_PASS] = json.dumps(
        {
            "label": "审稿",
            "dispatches": [
                {
                    "label": "审稿",
                    "status": "ok",
                    "seq": 7,
                    "recorded_at": 2.0,
                    "draft_sha256": _draft_hash("# 初筛\n" + "内容" * 400),
                    "result": {
                        "verdict": "pass",
                        "summary": "通过",
                        "items": _nine_items(),
                        "must_fix": [],
                    },
                }
            ],
        },
        ensure_ascii=False,
    )
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"]
    assert any("旧草稿" in item and "重新审稿" in item for item in result["missing"])


@pytest.mark.asyncio
async def test_run_id_scopes_the_review_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """With run_id given, only that run's journal is consulted — an older
    run's pass does not cover this one."""
    files = _full_files()
    # A second, newer run whose review is a revise.
    files[".agents/threads/short-1/workflows/task-run-2/status.json"] = json.dumps(
        {"run_id": "task-run-2", "name": "initial-coverage", "status": "completed", "updated_at": 9.0}
    )
    files[".agents/threads/short-1/workflows/task-run-2/journal/审稿.json"] = json.dumps(
        {
            "label": "审稿",
            "dispatches": [
                {
                    "label": "审稿",
                    "status": "ok",
                    "seq": 1,
                    "recorded_at": 8.0,
                    "result": {
                        "verdict": "revise",
                        "summary": "P0",
                        "items": _nine_items("revise"),
                        "must_fix": ["补 Q3"],
                    },
                }
            ],
        },
        ensure_ascii=False,
    )
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        run_id="task-run-2",
    )
    assert not result["done"]
    assert any("不是 pass" in item for item in result["missing"])




# ------------------------------------------------- round-4 invariants


@pytest.mark.asyncio
async def test_unreadable_review_journal_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A journal file that exists but cannot be read (or parsed) is 无法核对
    — never a silent skip that reads as 'no review'."""
    files = _full_files()
    files[JOURNAL_PASS] = "{broken json"

    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        run_id="task-run-1",
        thread_id="short-1",
    )
    assert not result["done"]
    assert any("不可解析" in item and "请重试" in item for item in result["missing"])


@pytest.mark.asyncio
async def test_last_review_record_judged_even_when_not_ok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The LAST review record is selected before any filtering: an earlier
    pass followed by a failed re-review dispatch is NOT a pass."""
    files = _full_files()
    files[JOURNAL_PASS] = json.dumps(
        {
            "label": "审稿",
            "dispatches": [
                {
                    "label": "审稿",
                    "status": "ok",
                    "seq": 5,
                    "recorded_at": 1.0,
                    "result": {"verdict": "pass", "summary": "ok", "draft_sha256": "a" * 64},
                },
                {
                    "label": "复审 1",
                    "status": "timeout",
                    "seq": 6,
                    "recorded_at": 2.0,
                    "error": "timed out",
                },
            ],
        },
        ensure_ascii=False,
    )
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        run_id="task-run-1",
        thread_id="short-1",
    )
    assert not result["done"]
    assert any("最后一次审稿派发未成功" in item for item in result["missing"])


@pytest.mark.asyncio
async def test_review_scan_stays_inside_the_calling_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without run_id, the newest-run discovery globs only this thread's
    directories — a newer run in ANOTHER thread cannot stand in."""
    files = _full_files()
    # Another thread's run, newer than ours.
    files[".agents/threads/other01/workflows/task-run-9/status.json"] = json.dumps(
        {"run_id": "task-run-9", "name": "initial-coverage", "status": "completed", "updated_at": 99.0}
    )
    files[".agents/threads/other01/workflows/task-run-9/journal/审稿.json"] = json.dumps(
        {
            "label": "审稿",
            "dispatches": [
                {
                    "label": "审稿",
                    "status": "ok",
                    "seq": 1,
                    "recorded_at": 90.0,
                    "draft_sha256": "a" * 64,
                    "result": {
                        "verdict": "pass",
                        "summary": "ok",
                        "items": _nine_items(),
                        "must_fix": [],
                    },
                }
            ],
        },
        ensure_ascii=False,
    )
    # Our thread's pass carries a MISMATCHED hash → missing.
    files[JOURNAL_PASS] = json.dumps(
        {
            "label": "审稿",
            "dispatches": [
                {
                    "label": "审稿",
                    "status": "ok",
                    "seq": 7,
                    "recorded_at": 2.0,
                    "draft_sha256": "f" * 64,
                    "result": {
                        "verdict": "pass",
                        "summary": "ok",
                        "items": _nine_items(),
                        "must_fix": [],
                    },
                }
            ],
        },
        ensure_ascii=False,
    )
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"]
    assert any("旧草稿" in item or "重新审稿" in item for item in result["missing"])


@pytest.mark.asyncio
async def test_unknown_name_reports_undefined_contract() -> None:
    result = await run_check_done(
        workflow="dalton-agenda",
        params={"ticker": "META", "as_of": "2026-10-23"},
        backend=_make_backend({}),
        workspace_id=WS,
    )
    assert result == {
        "done": False,
        "missing": ["dalton-agenda 尚未定义完成契约"],
        "warnings": [],
        "checked": {
            "workflow": "dalton-agenda",
            "since": result["checked"]["since"],
            "run_id": None,
        },
    }


def _freeze_execution_day(monkeypatch: pytest.MonkeyPatch, day: str) -> None:
    """Pin the tool's execution clock so mtime math cannot drift across a
    real midnight; mtimes then state exactly where they sit between the
    report day and the execution day."""
    from datetime import datetime as _dt

    frozen = _dt.fromisoformat(f"{day}T00:00:00+00:00")

    def _today() -> Any:
        return frozen

    monkeypatch.setattr(check_done_tools, "_today_start_utc", _today)


# ------------------------------------------------- round-5 invariants


@pytest.mark.asyncio
async def test_modified_on_today_ignores_report_dates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``modified_on: "today"`` floors at the EXECUTION day: a file written
    on the release date — between release_date and today — is not fresh,
    even though release_date sits in the params."""
    from src.dalton.tools.check_done_tools import _check_artifact

    release_day = "2026-10-20"
    params = {
        "ticker": "META",
        "quarter": "FY26Q3",
        "workspace_dir": ".",
        "release_date": release_day,
    }
    artifact = {
        "path": "model/{ticker}-model-v*.xlsx",
        "glob": True,
        "min_count": 1,
        "min_bytes": 1000,
        "modified_on": "today",
    }
    files = {"model/META-model-v01.xlsx": "x" * 1200}
    _freeze_execution_day(monkeypatch, "2026-10-23")

    from datetime import datetime as _dt
    from datetime import timezone as _tz

    # Explicitly between the release day (10-20) and the execution day (10-23).
    stale = int(_dt(2026, 10, 20, 12, tzinfo=_tz.utc).timestamp())
    execution_day_start = int(_dt(2026, 10, 23, tzinfo=_tz.utc).timestamp())
    gap, _warn, _res = await _check_artifact(
        _make_backend(files, mtimes={"model/META-model-v01.xlsx": stale}),
        artifact,
        params,
    )
    assert any("不是本轮写的" in item and "model-v01" in item for item in gap)

    # Written ON the execution day (any time of it) is fresh.
    gap2, _warn2, _res2 = await _check_artifact(
        _make_backend(files, mtimes={"model/META-model-v01.xlsx": execution_day_start}),
        artifact,
        params,
    )
    assert not any("不是本轮写的" in item for item in gap2)


@pytest.mark.asyncio
async def test_one_final_model_version_across_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A higher version on disk is THE final model everywhere: mtime and
    size speak only about it — an old-mtime v01 does not fail freshness,
    and a stale v02 does."""
    from datetime import datetime as _dt
    from datetime import timezone as _tz
    from src.dalton.tools.check_done_tools import _check_artifact

    params = {
        "ticker": "META",
        "quarter": "FY26Q3",
        "workspace_dir": ".",
        "release_date": "2026-10-20",
    }
    artifact = {
        "path": "model/{ticker}-model-v*.xlsx",
        "glob": True,
        "min_count": 1,
        "min_bytes": 1000,
        "modified_on": "today",
    }
    files = {
        "model/META-model-v01.xlsx": "x" * 1200,
        "model/META-model-v02.xlsx": "y" * 1200,
    }
    _freeze_execution_day(monkeypatch, "2026-10-23")

    old = int(_dt(2026, 10, 20, 12, tzinfo=_tz.utc).timestamp())
    fresh = int(_dt(2026, 10, 23, tzinfo=_tz.utc).timestamp())
    # v01 old, v02 fresh: only v02 is checked — v01's stale mtime is history.
    gap, _w, _r = await _check_artifact(
        _make_backend(
            files,
            mtimes={"model/META-model-v01.xlsx": old, "model/META-model-v02.xlsx": fresh},
        ),
        artifact,
        params,
    )
    assert not any("不是本轮写的" in item for item in gap)

    # v02 stale → the ONE final file fails freshness.
    gap2, _w2, _r2 = await _check_artifact(
        _make_backend(
            files,
            mtimes={"model/META-model-v01.xlsx": old, "model/META-model-v02.xlsx": old},
        ),
        artifact,
        params,
    )
    flagged = [item for item in gap2 if "不是本轮写的" in item]
    assert flagged and all("model-v02" in item for item in flagged), flagged


@pytest.mark.asyncio
async def test_no_thread_identity_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without run_id AND without thread_id the run cannot be located — a
    missing entry, never a widened cross-thread glob."""
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(_full_files()),
        workspace_id=WS,
        run_id=None,
        thread_id=None,
    )
    assert not result["done"]
    assert any("缺少线程身份" in item for item in result["missing"])


# ------------------------------------------------- manual fallback path
# workflow.enabled=false: no run journal exists, so `manual: true` lets the
# reviewer JSON the analyst saved at the contract's manual_sidecar stand in —
# checked the same way (pass + draft_sha256 of the CURRENT draft).

MANUAL_SIDECAR = "research/2026-10-23-ic/review.json"
MANUAL_PARAMS = {**PARAMS, "manual": True}


def _manual_files(draft_sha: str | None = None, verdict: str = "pass") -> dict[str, str]:
    files = _full_files(with_review_pass=False)
    files[MANUAL_SIDECAR] = json.dumps(
        {
            "verdict": verdict,
            "summary": "ok",
            "items": _nine_items(),
            "must_fix": [],
            # The saving analyst writes the hash it computed itself; the
            # reviewer's reply never carried one.
            "draft_sha256": draft_sha or _draft_hash(files[DRAFT]),
        },
        ensure_ascii=False,
    )
    return files


async def _manual_check(monkeypatch: pytest.MonkeyPatch, files: dict[str, str], params: dict[str, Any]) -> dict[str, Any]:
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])
    return await run_check_done(
        workflow="initial-coverage",
        params=params,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )


@pytest.mark.asyncio
async def test_manual_matching_pass_sidecar_satisfies_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = await _manual_check(monkeypatch, _manual_files(), MANUAL_PARAMS)
    assert result["done"], result
    assert result["missing"] == []


@pytest.mark.asyncio
async def test_manual_stale_sidecar_hash_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    result = await _manual_check(monkeypatch, _manual_files(draft_sha="f" * 64), MANUAL_PARAMS)
    assert not result["done"]
    assert any("旧草稿" in item and "重新审稿" in item for item in result["missing"])


@pytest.mark.asyncio
async def test_manual_sidecar_last_verdict_must_be_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    files = _manual_files()
    passed = json.loads(files[MANUAL_SIDECAR])
    files[MANUAL_SIDECAR] = json.dumps([passed, {**passed, "verdict": "revise"}])
    result = await _manual_check(monkeypatch, files, MANUAL_PARAMS)
    assert not result["done"]
    assert any("不是 pass" in item for item in result["missing"])


@pytest.mark.asyncio
async def test_manual_sidecar_missing_check_items_is_an_invalid_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """手动路径与 journal 同一套契约（提示词第 1 批第 2 轮 #2）：缺 1–9
    检查项的 review.json 不能通过 check_done；pass 带 must_fix 也按 revise。"""
    files = _manual_files()
    doc = json.loads(files[MANUAL_SIDECAR])
    doc["items"] = doc["items"][:7]
    files[MANUAL_SIDECAR] = json.dumps(doc, ensure_ascii=False)
    result = await _manual_check(monkeypatch, files, MANUAL_PARAMS)
    assert not result["done"]
    assert any("审稿输出无效" in item and "1–9" in item for item in result["missing"])

    files = _manual_files()
    doc = json.loads(files[MANUAL_SIDECAR])
    doc["must_fix"] = ["补一句风险"]
    files[MANUAL_SIDECAR] = json.dumps(doc, ensure_ascii=False)
    result = await _manual_check(monkeypatch, files, MANUAL_PARAMS)
    assert not result["done"]
    assert any("不是 pass" in item for item in result["missing"])


@pytest.mark.asyncio
async def test_manual_without_sidecar_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    files = _manual_files()
    del files[MANUAL_SIDECAR]
    result = await _manual_check(monkeypatch, files, MANUAL_PARAMS)
    assert not result["done"]
    assert any(MANUAL_SIDECAR in item for item in result["missing"])


@pytest.mark.asyncio
async def test_without_manual_flag_sidecar_does_not_count(monkeypatch: pytest.MonkeyPatch) -> None:
    result = await _manual_check(monkeypatch, _manual_files(), PARAMS)
    assert not result["done"]
    assert any("run 目录" in item for item in result["missing"])


@pytest.mark.asyncio
async def test_manual_with_existing_run_dir_still_uses_the_journal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A workflow run exists for this thread: its journal (here a revise)
    decides, and a passing manual sidecar cannot override it."""
    files = _full_files()
    files[JOURNAL_PASS] = json.dumps(
        {
            "label": "审稿",
            "dispatches": [
                {
                    "label": "审稿",
                    "status": "ok",
                    "seq": 7,
                    "recorded_at": 2.0,
                    "result": {
                        "verdict": "revise",
                        "summary": "P0",
                        "items": _nine_items("revise"),
                        "must_fix": ["P0"],
                    },
                }
            ],
        },
        ensure_ascii=False,
    )
    files[MANUAL_SIDECAR] = _manual_files()[MANUAL_SIDECAR]
    result = await _manual_check(monkeypatch, files, MANUAL_PARAMS)
    assert not result["done"]
    assert any("不是 pass" in item and "本次 run" in item for item in result["missing"])


# ------------------------------------------------- chief_of_staff binding


def _tool_call(workflow: str) -> dict[str, Any]:
    return {
        "name": "dalton_check_done",
        "args": {
            "workflow": workflow,
            "params": {
                "home_dir": ".",
                "end": "2026-10-23",
                "as_of": "2026-10-23",
                "coverage_path": "c.json",
            },
        },
        "id": "call-1",
        "type": "tool_call",
    }


@pytest.mark.asyncio
async def test_chief_of_staff_check_done_only_accepts_weekly_review() -> None:
    from src.dalton.tools import build_dalton_tools

    tools = {t.name: t for t in build_dalton_tools("chief_of_staff")}
    assert "dalton_check_done" in tools
    assert "check_language" in tools
    assert "publish_report" not in tools
    assert "check_draft" not in tools

    analyst_tools = {t.name: t for t in build_dalton_tools("analyst")}
    assert {"check_draft", "check_language", "publish_report"}.issubset(analyst_tools)

    tool = tools["dalton_check_done"]

    for company_wf in ("initial-coverage", "dalton-earnings-flash", "dalton-stock-move"):
        refused = json.loads((await tool.ainvoke(_tool_call(company_wf))).content)
        assert refused["done"] is False
        assert refused["missing"] == [
            "该角色只能核对 dalton-earnings-calendar、weekly-coverage-review"
        ]

    # weekly-coverage-review and dalton-earnings-calendar pass the role gate and
    # reach the real check (no backend bound here → the no-backend missing, not the role refusal).
    for home_wf in ("weekly-coverage-review", "dalton-earnings-calendar"):
        allowed_res = json.loads((await tool.ainvoke(_tool_call(home_wf))).content)
        assert allowed_res["done"] is False
        assert allowed_res["missing"] == ["当前没有可用的文件后端，无法核对工作区产物。"]


@pytest.mark.asyncio
async def test_analyst_check_done_has_no_role_restriction() -> None:
    tool = check_done_tools.create_check_done_tools(None)[0]
    result = json.loads((await tool.ainvoke(_tool_call("initial-coverage"))).content)
    assert all("该角色" not in item for item in result["missing"])


@pytest.mark.asyncio
async def test_manual_sidecar_refused_while_an_unfinished_run_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An in-flight or crashed run has workflow.js and a journal but no
    status.json yet: that is still a run, so a passing manual review.json
    must not stand in for the journal's revise."""
    files = _manual_files()
    files[".agents/threads/short-1/workflows/task-run-3/workflow.js"] = "return 1;"
    files[".agents/threads/short-1/workflows/task-run-3/journal/审稿.json"] = json.dumps(
        {
            "label": "审稿",
            "dispatches": [
                {"label": "审稿", "status": "ok", "seq": 1, "recorded_at": 1.0,
                 "result": {"verdict": "revise", "summary": "P0", "items": _nine_items("revise"), "must_fix": ["P0"]}}
            ],
        },
        ensure_ascii=False,
    )
    result = await _manual_check(monkeypatch, files, MANUAL_PARAMS)
    assert not result["done"], result


@pytest.mark.asyncio
async def test_unfinished_newer_run_blocks_falling_back_to_an_older_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older finished run passed review; a newer run on the same thread is
    still going (no status.json) and its review said revise. Without run_id the
    check must not fall back to the older pass."""
    files = _full_files()  # includes the finished task-run-1 with a pass
    files[".agents/threads/short-1/workflows/task-run-4/workflow.js"] = "return 1;"
    files[".agents/threads/short-1/workflows/task-run-4/journal/审稿.json"] = json.dumps(
        {"label": "审稿", "dispatches": [{"label": "审稿", "status": "ok", "seq": 1, "recorded_at": 9.0,
          "result": {"verdict": "revise", "summary": "P0", "items": _nine_items("revise"), "must_fix": ["P0"]}}]},
        ensure_ascii=False,
    )
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])
    result = await run_check_done(
        workflow="initial-coverage", params=PARAMS, backend=_make_backend(files), workspace_id=WS, thread_id="short-1"
    )
    assert not result["done"]
    assert any("未结束" in item for item in result["missing"]), result["missing"]


@pytest.mark.asyncio
async def test_corrupt_newer_status_blocks_falling_back_to_an_older_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newer run's truncated status.json cannot be told apart from the
    newest run of this workflow, so the older pass must not stand in."""
    files = _full_files()
    files[".agents/threads/short-1/workflows/task-run-6/workflow.js"] = "return 1;"
    files[".agents/threads/short-1/workflows/task-run-6/status.json"] = '{"name": "initial-cov'
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])
    result = await run_check_done(
        workflow="initial-coverage", params=PARAMS, backend=_make_backend(files), workspace_id=WS, thread_id="short-1"
    )
    assert not result["done"]
    assert any("损坏" in item for item in result["missing"]), result["missing"]

    # A readable status.json with no name: same undeterminable situation.
    files[".agents/threads/short-1/workflows/task-run-6/status.json"] = '{"updated_at": 9.0}'
    result = await run_check_done(
        workflow="initial-coverage", params=PARAMS, backend=_make_backend(files), workspace_id=WS, thread_id="short-1"
    )
    assert not result["done"]
    assert any("缺少 name" in item for item in result["missing"]), result["missing"]


@pytest.mark.asyncio
async def test_newer_status_of_another_workflow_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newer run's status.json that parses and names a DIFFERENT workflow is
    safely skipped; the older same-name run decides."""
    files = _full_files()
    files[".agents/threads/short-1/workflows/task-run-6/workflow.js"] = "return 1;"
    files[".agents/threads/short-1/workflows/task-run-6/status.json"] = json.dumps(
        {"run_id": "task-run-6", "name": "full-coverage", "status": "completed", "updated_at": 9.0}
    )
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])
    result = await run_check_done(
        workflow="initial-coverage", params=PARAMS, backend=_make_backend(files), workspace_id=WS, thread_id="short-1"
    )
    assert result["done"], result["missing"]


@pytest.mark.asyncio
async def test_manual_sidecar_refused_when_only_a_journal_marks_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The launch snapshot (workflow.js) failed to write, but the run's journal
    exists: that is a run, so the manual review.json does not count."""
    files = _manual_files()
    files[".agents/threads/short-1/workflows/task-run-5/journal/审稿.json"] = json.dumps(
        {"label": "审稿", "dispatches": [{"label": "审稿", "status": "ok", "seq": 1, "recorded_at": 1.0,
          "result": {"verdict": "revise", "summary": "P0", "items": _nine_items("revise"), "must_fix": ["P0"]}}]},
        ensure_ascii=False,
    )
    result = await _manual_check(monkeypatch, files, MANUAL_PARAMS)
    assert not result["done"], result


# ------------------------------------------------- multi-step skill contracts


def _sidecar_for(draft_text: str) -> str:
    return (
        "# 数字核验报告\n- **草稿哈希**：`" + _draft_hash(draft_text)[:16] + "…`\n"
    )


PREVIEW_PARAMS = {"ticker": "META", "quarter": "FY26Q3", "as_of": "2026-10-23"}
PREVIEW_DRAFT = "drafts/2026-10-23-preview-FY26Q3.md"
PREVIEW_PUSH = "research/push/2026-10-23-earnings-preview-FY26Q3.md"
PREVIEW_PRED = "research/2026-10-23-preview-FY26Q3/predictions.json"


def _preview_files(draft_text: str = "# 前瞻\n" + "判断" * 300) -> dict[str, str]:
    push_text = "## 结论\n维持。\n"
    return {
        PREVIEW_DRAFT: draft_text,
        "drafts/2026-10-23-preview-FY26Q3.audit.md": _sidecar_for(draft_text),
        f"{PREVIEW_DRAFT}.language.json": _language_json(draft_text),
        PREVIEW_PUSH: push_text,
        f"{PREVIEW_PUSH}.language.json": _language_json(push_text),
        PREVIEW_PRED: json.dumps({"predictions": [{"id": "P1", "metric": "revenue"}] * 3}),
    }


@pytest.mark.asyncio
async def test_earnings_preview_complete_reports_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_knowledge(monkeypatch, ["drivers", "debate"])
    _patch_verdicts(monkeypatch, [_verdict_row("NO_CHANGE", trigger_kind="earnings")])
    backend = _make_backend(_preview_files())
    result = await run_check_done(
        workflow="dalton-earnings-preview",
        params=PREVIEW_PARAMS,
        backend=backend,
        workspace_id=WS,
        thread_id="short-1",
    )
    assert result["done"] is True, result["missing"]
    # The strict predictions validator really re-ran.
    assert any(
        "predictions.py validate" in call.args[0] and "--strict" in call.args[0]
        for call in backend.aexecute.call_args_list
    )


@pytest.mark.asyncio
async def test_earnings_preview_reports_each_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failed strict validation, a sidecar of an older draft, a missing debate
    version and a verdict on the wrong trigger are four separate gaps."""
    files = _preview_files()
    files[PREVIEW_DRAFT] = files[PREVIEW_DRAFT] + "\n改稿后新增一段。"
    _patch_knowledge(monkeypatch, ["drivers"])
    _patch_verdicts(monkeypatch, [_verdict_row("NO_CHANGE", trigger_kind="manual")])
    result = await run_check_done(
        workflow="dalton-earnings-preview",
        params=PREVIEW_PARAMS,
        backend=_make_backend(files, validator_exit=1),
        workspace_id=WS,
        thread_id="short-1",
    )
    missing = result["missing"]
    assert result["done"] is False
    assert any("校验未通过" in m and "predictions.py" in m for m in missing)
    assert any("旧草稿" in m for m in missing)
    assert any("知识层 debate" in m for m in missing)
    assert any("trigger_kind=earnings" in m for m in missing)


FLASH_PUSH = "research/push/2026-10-23-earnings-flash-FY26Q3.md"
MOVE_PUSH = "research/push/2026-10-23-stock-move.md"


def _round1_only_language_json(draft_text: str) -> str:
    doc = json.loads(_language_json(draft_text))
    doc["rounds"] = [doc["rounds"][0]]
    return json.dumps(doc, ensure_ascii=False)


@pytest.mark.asyncio
async def test_earnings_flash_needs_research_note_and_earnings_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    params = {"ticker": "META", "quarter": "FY26Q3", "as_of": "2026-10-23"}
    push_text = "## 结论\n强化。\n"
    note = {
        "research/2026-10-23-flash-FY26Q3.md": "快讯" * 200,
        FLASH_PUSH: push_text,
        f"{FLASH_PUSH}.language.json": _language_json(push_text),
    }
    _patch_knowledge(monkeypatch, [])
    _patch_verdicts(monkeypatch, [_verdict_row("THESIS_STRENGTHENED", trigger_kind="earnings")])
    done = await run_check_done(
        workflow="dalton-earnings-flash", params=params,
        backend=_make_backend(note), workspace_id=WS, thread_id="short-1",
    )
    assert done["done"] is True, done["missing"]

    round1_only = dict(note)
    round1_only[f"{FLASH_PUSH}.language.json"] = _round1_only_language_json(push_text)
    missing_r2 = await run_check_done(
        workflow="dalton-earnings-flash", params=params,
        backend=_make_backend(round1_only), workspace_id=WS, thread_id="short-1",
    )
    assert missing_r2["done"] is False
    assert any("缺少第 2 轮" in m and FLASH_PUSH in m for m in missing_r2["missing"])

    # Stale push draft (mtime earlier than this run's start) fails.
    stale_res = await run_check_done(
        workflow="dalton-earnings-flash",
        params=params,
        backend=_make_backend(note, mtimes={FLASH_PUSH: 1_700_000_000}),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert stale_res["done"] is False
    assert any("早于本轮运行开始时间" in m and FLASH_PUSH in m for m in stale_res["missing"])

    gap = await run_check_done(
        workflow="dalton-earnings-flash", params=params,
        backend=_make_backend({}), workspace_id=WS, thread_id="short-1",
    )
    assert any("research/2026-10-23-flash-FY26Q3.md" in m for m in gap["missing"])
    assert any("缺少推送稿" in m and FLASH_PUSH in m for m in gap["missing"])


@pytest.mark.asyncio
async def test_flash_note_path_param_checks_the_user_named_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user-named delivery file (audit #14: DHI's update note) is what the
    flash contract checks when note_path is passed — never the conventional
    research/<D>-flash-<quarter>.md this run did not write."""
    _patch_knowledge(monkeypatch, [])
    _patch_verdicts(monkeypatch, [_verdict_row("THESIS_STRENGTHENED", trigger_kind="earnings")])
    push_text = "## 结论\n更新。\n"
    note_path = "research/2026-10-23-update-FY26Q3.md"
    files = {
        note_path: "快讯更新" * 120,
        FLASH_PUSH: push_text,
        f"{FLASH_PUSH}.language.json": _language_json(push_text),
    }
    result = await run_check_done(
        workflow="dalton-earnings-flash",
        params={
            "ticker": "META",
            "quarter": "FY26Q3",
            "as_of": "2026-10-23",
            "note_path": note_path,
        },
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert result["done"], result["missing"]
    # 未传 note_path 时仍核对默认路径，由既有的
    # test_earnings_flash_needs_research_note_and_earnings_verdict 锁定
    # （后端无任何 flash 文件时缺项点名 research/<D>-flash-<季度>.md）。


@pytest.mark.asyncio
async def test_flash_note_path_shape_violations_are_gaps_not_blessings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit note_path must stay inside the workspace, under research/,
    with the declared .md suffix — the contract must not be usable to bless an
    unrelated file (each bad path exists and is fresh, so only the shape
    validation stands between it and a pass)."""
    _patch_knowledge(monkeypatch, [])
    _patch_verdicts(monkeypatch, [_verdict_row("THESIS_STRENGTHENED", trigger_kind="earnings")])
    push_text = "## 结论\n更新。\n"
    for bad_path, needle in (
        ("drafts/2026-10-23-update.md", "不在契约声明的 research/ 下"),
        ("research/2026-10-23-update.txt", "扩展名"),
        ("../outside-workspace.md", "越出工作区"),
    ):
        files = {
            bad_path: "用户点名的交付文件" * 60,
            FLASH_PUSH: push_text,
            f"{FLASH_PUSH}.language.json": _language_json(push_text),
        }
        result = await run_check_done(
            workflow="dalton-earnings-flash",
            params={
                "ticker": "META",
                "quarter": "FY26Q3",
                "as_of": "2026-10-23",
                "note_path": bad_path,
            },
            backend=_make_backend(files),
            workspace_id=WS,
            thread_id="short-1",
        )
        assert not result["done"], bad_path
        assert any(needle in m and bad_path in m for m in result["missing"]), bad_path


@pytest.mark.asyncio
async def test_flash_note_path_symlink_escape_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """audit r1 #6: ``research/update.md`` symlinked outside the workspace
    passes every string check (research/ root, .md suffix, file present) —
    only resolving the real path IN the sandbox catches it. An in-workspace
    symlink into another top-level directory is rejected the same way."""
    _patch_knowledge(monkeypatch, [])
    _patch_verdicts(monkeypatch, [_verdict_row("THESIS_STRENGTHENED", trigger_kind="earnings")])
    push_text = "## 结论\n更新。\n"
    for link, target, needle in (
        ("research/2026-10-23-update.md", "/etc/passwd", "真实路径越出当前工作区"),
        ("research/2026-10-23-update.md", "/fake-ws/drafts/real-note.md", "解析后的真实文件不在契约声明的 research/ 下"),
    ):
        files = {
            link: "用户点名的交付文件" * 60,
            FLASH_PUSH: push_text,
            f"{FLASH_PUSH}.language.json": _language_json(push_text),
        }
        result = await run_check_done(
            workflow="dalton-earnings-flash",
            params={
                "ticker": "META",
                "quarter": "FY26Q3",
                "as_of": "2026-10-23",
                "note_path": link,
            },
            backend=_make_backend(files, realpaths={link: target}),
            workspace_id=WS,
            thread_id="short-1",
        )
        assert not result["done"], target
        assert any(needle in m and link in m for m in result["missing"]), target


@pytest.mark.asyncio
async def test_flash_note_path_unresolvable_reports_string_only_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the sandbox cannot resolve the real path, the string checks stand
    (the file is valid, the check passes) and the result says real-path
    resolution was not performed."""
    _patch_knowledge(monkeypatch, [])
    _patch_verdicts(monkeypatch, [_verdict_row("THESIS_STRENGTHENED", trigger_kind="earnings")])
    push_text = "## 结论\n更新。\n"
    note_path = "research/2026-10-23-update-FY26Q3.md"
    files = {
        note_path: "快讯更新" * 120,
        FLASH_PUSH: push_text,
        f"{FLASH_PUSH}.language.json": _language_json(push_text),
    }
    result = await run_check_done(
        workflow="dalton-earnings-flash",
        params={
            "ticker": "META",
            "quarter": "FY26Q3",
            "as_of": "2026-10-23",
            "note_path": note_path,
        },
        # Empty target: realpath exits 1 — resolution unavailable.
        backend=_make_backend(files, realpaths={note_path: ""}),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert result["done"], result["missing"]
    assert any("未能解析真实路径" in w and note_path in w for w in result["warnings"])


class _LocalShellBackend:
    """最小本地执行 backend（audit r2 #4 的符号链接语义测试专用）。

    仓库的测试辅助都是字典文件表 + 命令脚本（`_make_backend`），模拟不出
    "normpath 折叠与 realpath 解析指向不同文件"的真实语义，所以这里用真实
    文件系统：`aexecute` 以真实 shell 在工作区目录内执行命令，
    `aread_text`/`aglob_paths` 读真实文件。唯一例外是 `stat -c %Y`：生产沙箱
    是 Linux（GNU stat），macOS 的 BSD stat 不认这个写法，进程内翻译成
    os.stat；realpath / wc / test / find 走真实 shell。"""

    def __init__(self, workspace_dir: str) -> None:
        self.workspace_dir = workspace_dir

    async def aread_text(self, path: str) -> str | None:
        target = Path(path) if path.startswith("/") else Path(self.workspace_dir) / path
        try:
            return target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None

    async def aglob_paths(self, pattern: str, path: str = ".") -> list[str]:
        root = Path(self.workspace_dir)
        return sorted(str(m.relative_to(root)) for m in root.glob(pattern) if m.is_file())

    async def aexecute(self, command: str, *, timeout: int | None = None) -> Any:
        class _Response:
            def __init__(self, output: str, exit_code: int) -> None:
                self.output = output
                self.exit_code = exit_code

        body = command
        if body.startswith("cd ") and " && " in body:
            body = body.split(" && ", 1)[1]
        stat_match = re.fullmatch(r"stat -c %Y (.+)", body)
        if stat_match:
            target = stat_match.group(1).strip().strip("'\"")
            p = Path(target) if target.startswith("/") else Path(self.workspace_dir) / target
            try:
                return _Response(str(int(p.stat().st_mtime)), 0)
            except OSError:
                return _Response("", 1)
        proc = await asyncio.create_subprocess_shell(
            body,
            cwd=self.workspace_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await proc.communicate()
        return _Response(out.decode("utf-8", "replace"), proc.returncode or 0)


@pytest.mark.asyncio
async def test_flash_note_path_symlink_dir_with_dotdot_is_rejected_on_real_fs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """audit r2 #4，真实文件系统复现：``research/hop -> /outside/subdir``，
    传入 ``research/hop/../report.md``——字符串层 normpath 会把它折叠成工作区内
    的 ``research/report.md``（工作区里恰好存在），而 shell 实际读取的是
    ``/outside/report.md``。校验必须按原始路径在沙箱内解析并判越界，后续
    wc/stat 也必须用解析后的真实路径（同一个文件）。"""
    _patch_knowledge(monkeypatch, [])
    _patch_verdicts(monkeypatch, [_verdict_row("THESIS_STRENGTHENED", trigger_kind="earnings")])
    push_text = "## 结论\n更新。\n"
    ws = tmp_path / "ws"
    (ws / "research" / "push").mkdir(parents=True)
    # 工作区内的同名文件：让"normpath 先折叠"的旧实现对位校验通过。
    (ws / "research" / "report.md").write_text("工作区内的真实文件" * 40, encoding="utf-8")
    # 工作区外的链接目标：外部文件也满足大小要求，只有真实路径解析能拦住。
    # hop -> outside/subdir，于是 research/hop/../report.md 解析到 outside/report.md
    # （链接目标目录的父级，工作区之外）。
    outside = tmp_path / "outside" / "subdir"
    outside.mkdir(parents=True)
    (tmp_path / "outside" / "report.md").write_text("外部文件内容" * 60, encoding="utf-8")
    os.symlink(outside, ws / "research" / "hop")
    flash_push = ws / "research" / "push" / "2026-10-23-earnings-flash-FY26Q3.md"
    flash_push.write_text(push_text, encoding="utf-8")
    (ws / "research" / "push" / "2026-10-23-earnings-flash-FY26Q3.md.language.json").write_text(
        _language_json(push_text), encoding="utf-8"
    )
    backend = _LocalShellBackend(str(ws))

    params = {
        "ticker": "META",
        "quarter": "FY26Q3",
        "as_of": "2026-10-23",
        "note_path": "research/hop/../report.md",
    }
    result = await run_check_done(
        workflow="dalton-earnings-flash",
        params=params,
        backend=backend,
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"], result["missing"]
    assert any(
        "真实路径越出当前工作区" in m and "research/hop/../report.md" in m
        for m in result["missing"]
    )

    # 正向对照（同一真实工作区、同一 backend）：普通文件通过，证明上一条的
    # 缺项来自真实路径解析，而不是本地 backend 本身坏掉。
    ok_result = await run_check_done(
        workflow="dalton-earnings-flash",
        params={**params, "note_path": "research/report.md"},
        backend=_LocalShellBackend(str(ws)),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert ok_result["done"], ok_result["missing"]



@pytest.mark.asyncio
async def test_flash_note_path_symlink_to_wrong_suffix_is_rejected_on_real_fs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """audit r3：``research/report.md`` 链接到工作区内的 ``research/report.txt``——
    原始拼写的扩展名合规，真实文件不是。真实路径也要按契约扩展名校验。"""
    _patch_knowledge(monkeypatch, [])
    _patch_verdicts(monkeypatch, [_verdict_row("THESIS_STRENGTHENED", trigger_kind="earnings")])
    push_text = "## 结论\n更新。\n"
    ws = tmp_path / "ws"
    (ws / "research" / "push").mkdir(parents=True)
    (ws / "research" / "report.txt").write_text("纯文本" * 200, encoding="utf-8")
    os.symlink(ws / "research" / "report.txt", ws / "research" / "report.md")
    flash_push = ws / "research" / "push" / "2026-10-23-earnings-flash-FY26Q3.md"
    flash_push.write_text(push_text, encoding="utf-8")
    (ws / "research" / "push" / "2026-10-23-earnings-flash-FY26Q3.md.language.json").write_text(
        _language_json(push_text), encoding="utf-8"
    )
    result = await run_check_done(
        workflow="dalton-earnings-flash",
        params={
            "ticker": "META",
            "quarter": "FY26Q3",
            "as_of": "2026-10-23",
            "note_path": "research/report.md",
        },
        backend=_LocalShellBackend(str(ws)),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"], result["missing"]
    assert any("真实文件扩展名须为 .md" in m for m in result["missing"])

MOVE_PARAMS = {"ticker": "META", "as_of": "2026-10-23"}
MOVE_FILES = {"research/2026-10-23-stock-move.md": "归因" * 200}


@pytest.mark.asyncio
async def test_stock_move_no_change_needs_no_knowledge_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Every call in this test names a conversation run; give it a readable
    # start so the window anchors (a named run without one is its own case).
    monkeypatch.setattr(
        check_done_tools,
        "_run_start_epoch",
        create_autospec(
            check_done_tools._run_start_epoch,
            return_value=int(time.time()) - 3600,
        ),
    )
    _patch_knowledge(monkeypatch, [])
    _patch_verdicts(
        monkeypatch,
        [
            _verdict_row(
                "NO_CHANGE",
                trigger_kind="price_move",
                run_id="run-nc",
                payoff={"changed": False, "reason": "none"},
            )
        ],
    )
    result = await run_check_done(
        workflow="dalton-stock-move",
        params=MOVE_PARAMS,
        backend=_make_backend(MOVE_FILES),
        workspace_id=WS,
        thread_id="short-1",
        conversation_run_id="run-nc",
    )
    assert result["done"] is True, result["missing"]

    # An older push draft sitting at MOVE_PUSH from a prior run is also skipped when NO_CHANGE.
    old_push = "## 结论\n旧推送稿。\n"
    with_stale_push = {
        **MOVE_FILES,
        MOVE_PUSH: old_push,
        f"{MOVE_PUSH}.language.json": _language_json(old_push),
    }
    stale_no_change = await run_check_done(
        workflow="dalton-stock-move",
        params=MOVE_PARAMS,
        backend=_make_backend(with_stale_push, mtimes={MOVE_PUSH: 1_700_000_000}),
        workspace_id=WS,
        thread_id="short-1",
        conversation_run_id="run-nc",
    )
    assert stale_no_change["done"] is True, stale_no_change["missing"]

    # NO_CHANGE with a fresh push draft written in this round and reviewed for 2 rounds also passes.
    fresh_no_change = await run_check_done(
        workflow="dalton-stock-move",
        params=MOVE_PARAMS,
        backend=_make_backend(with_stale_push),
        workspace_id=WS,
        thread_id="short-1",
        conversation_run_id="run-nc",
    )
    assert fresh_no_change["done"] is True, fresh_no_change["missing"]

    # Same-day morning run had THESIS_STRENGTHENED (and updated debate), while the
    # current afternoon run has NO_CHANGE and no push draft of its own -> passes.
    _patch_knowledge(monkeypatch, ["debate"])
    _patch_verdicts(
        monkeypatch,
        [
            _verdict_row(
                "THESIS_STRENGTHENED",
                trigger_kind="price_move",
                run_id="run-morning",
                payoff={"changed": False, "reason": "none"},
            ),
            _verdict_row(
                "NO_CHANGE",
                trigger_kind="price_move",
                run_id="run-afternoon",
                payoff={"changed": False, "reason": "none"},
            ),
        ],
    )
    afternoon_no_change = await run_check_done(
        workflow="dalton-stock-move",
        params=MOVE_PARAMS,
        backend=_make_backend(MOVE_FILES),
        workspace_id=WS,
        thread_id="short-1",
        conversation_run_id="run-afternoon",
    )
    assert afternoon_no_change["done"] is True, afternoon_no_change["missing"]

    # When the current run's verdict cannot be fetched (run_id has no verdict row)
    # and there is no push draft -> does NOT skip, reports missing push draft.
    missing_exec_verdict = await run_check_done(
        workflow="dalton-stock-move",
        params=MOVE_PARAMS,
        backend=_make_backend(MOVE_FILES),
        workspace_id=WS,
        thread_id="short-1",
        conversation_run_id="run-unrecorded",
    )
    assert missing_exec_verdict["done"] is False
    assert any("缺少推送稿" in m and MOVE_PUSH in m for m in missing_exec_verdict["missing"])


@pytest.mark.asyncio
async def test_stock_move_changed_verdict_requires_a_knowledge_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    push_up_text = "## 结论\n单日大涨 6%，论点强化。\n"
    _patch_knowledge(monkeypatch, [])
    _patch_verdicts(
        monkeypatch,
        [
            _verdict_row(
                "THESIS_WEAKENED",
                trigger_kind="price_move",
                run_id="conv-run-14pm",
                payoff={"changed": True, "reason": "price_crossed_band"},
            )
        ],
    )
    result = await run_check_done(
        workflow="dalton-stock-move", params=MOVE_PARAMS,
        backend=_make_backend(MOVE_FILES), workspace_id=WS, thread_id="short-1",
    )
    assert result["done"] is False
    assert any("THESIS_WEAKENED" in m and "非 NO_CHANGE" in m for m in result["missing"])
    assert any("缺少推送稿" in m and MOVE_PUSH in m for m in result["missing"])

    _patch_knowledge(monkeypatch, ["debate"])
    move_round1 = {
        **MOVE_FILES,
        MOVE_PUSH: push_up_text,
        f"{MOVE_PUSH}.language.json": _round1_only_language_json(push_up_text),
    }
    r1_res = await run_check_done(
        workflow="dalton-stock-move", params=MOVE_PARAMS,
        backend=_make_backend(move_round1), workspace_id=WS, thread_id="short-1",
    )
    assert r1_res["done"] is False
    assert any("缺少第 2 轮" in m and MOVE_PUSH in m for m in r1_res["missing"])

    move_up_done = {
        **MOVE_FILES,
        MOVE_PUSH: push_up_text,
        f"{MOVE_PUSH}.language.json": _language_json(push_up_text),
    }
    result = await run_check_done(
        workflow="dalton-stock-move", params=MOVE_PARAMS,
        backend=_make_backend(move_up_done), workspace_id=WS, thread_id="short-1",
    )
    assert result["done"] is True, result["missing"]

    # Same-thread two-round regression THROUGH THE TOOL ENTRYPOINT (`dalton_check_done`
    # tool itself, `config` carries `run_id="conv-run-14pm"`, tool args omit `run_id`):
    # Thread created at 09:00 UTC; morning run wrote MOVE_PUSH at 10:00 UTC and
    # completed 2 rounds; afternoon run created at 14:00 UTC without rewriting -> fails.
    morning_9am = int(datetime(2026, 10, 23, 9, 0, tzinfo=timezone.utc).timestamp())
    morning_10am = int(datetime(2026, 10, 23, 10, 0, tzinfo=timezone.utc).timestamp())
    afternoon_14pm = int(datetime(2026, 10, 23, 14, 0, tzinfo=timezone.utc).timestamp())
    _patch_knowledge(
        monkeypatch,
        ["debate"],
        start_epochs={
            "short-1": morning_9am,
            "conv-run-14pm": afternoon_14pm,
        },
    )
    tool_cfg = {
        "configurable": {
            "user_id": "user-1",
            "workspace_id": WS,
            "thread_id": "short-1",
            "run_id": "conv-run-14pm",
        }
    }
    stale_tool = check_done_tools.create_check_done_tools(
        _make_backend(move_up_done, mtimes={MOVE_PUSH: morning_10am})
    )[0]
    stale_msg = await stale_tool.ainvoke(
        {
            "name": "dalton_check_done",
            "args": {"workflow": "dalton-stock-move", "params": MOVE_PARAMS},
            "id": "call-move-stale",
            "type": "tool_call",
        },
        config=tool_cfg,
    )
    stale_same_day = json.loads(stale_msg.content)
    assert stale_same_day["done"] is False
    assert any("早于本轮运行开始时间" in m and MOVE_PUSH in m for m in stale_same_day["missing"])

    # Once the afternoon run rewrites MOVE_PUSH at/after 14:00 UTC and reviews 2 rounds,
    # calling `dalton_check_done` through the tool entrypoint passes.
    push_down_text = "## 结论\n盘中回落下跌 5%，核心支柱削弱。\n"
    move_down_done = {
        **MOVE_FILES,
        MOVE_PUSH: push_down_text,
        f"{MOVE_PUSH}.language.json": _language_json(push_down_text),
    }
    fresh_tool = check_done_tools.create_check_done_tools(
        _make_backend(move_down_done, mtimes={MOVE_PUSH: afternoon_14pm})
    )[0]
    fresh_msg = await fresh_tool.ainvoke(
        {
            "name": "dalton_check_done",
            "args": {"workflow": "dalton-stock-move", "params": MOVE_PARAMS},
            "id": "call-move-fresh",
            "type": "tool_call",
        },
        config=tool_cfg,
    )
    down_ok = json.loads(fresh_msg.content)
    assert down_ok["done"] is True, down_ok["missing"]


@pytest.mark.asyncio
async def test_preview_and_deep_require_push_draft_even_when_main_draft_reviewed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    push_text = "## 结论\n维持。\n"
    _patch_knowledge(monkeypatch, ["drivers", "debate"])
    _patch_verdicts(monkeypatch, [_verdict_row("NO_CHANGE", trigger_kind="earnings")])

    # 1. dalton-earnings-preview: main draft has 2 rounds of language review, but push draft is missing.
    preview_no_push = _preview_files()
    preview_no_push.pop(PREVIEW_PUSH)
    preview_no_push.pop(f"{PREVIEW_PUSH}.language.json")
    missing_push = await run_check_done(
        workflow="dalton-earnings-preview",
        params=PREVIEW_PARAMS,
        backend=_make_backend(preview_no_push),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert missing_push["done"] is False
    assert any("缺少推送稿" in m and PREVIEW_PUSH in m for m in missing_push["missing"])

    # Push draft with round 1 only -> reports missing round 2.
    preview_r1 = dict(preview_no_push)
    preview_r1[PREVIEW_PUSH] = push_text
    preview_r1[f"{PREVIEW_PUSH}.language.json"] = _round1_only_language_json(push_text)
    r1_res = await run_check_done(
        workflow="dalton-earnings-preview",
        params=PREVIEW_PARAMS,
        backend=_make_backend(preview_r1),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert r1_res["done"] is False
    assert any("缺少第 2 轮" in m and PREVIEW_PUSH in m for m in r1_res["missing"])

    # Push draft written in this round + 2 rounds complete -> passes.
    preview_ok = dict(preview_no_push)
    preview_ok[PREVIEW_PUSH] = push_text
    preview_ok[f"{PREVIEW_PUSH}.language.json"] = _language_json(push_text)
    ok_res = await run_check_done(
        workflow="dalton-earnings-preview",
        params=PREVIEW_PARAMS,
        backend=_make_backend(preview_ok),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert ok_res["done"] is True, ok_res["missing"]

    # 2. earnings-deep-update: main draft has 2 rounds of language review, but push draft is missing.
    deep_params = {
        "ticker": "META",
        "quarter": "FY26Q3",
        "workspace_dir": ".",
        "release_date": "2026-10-23",
        "manual": True,
    }
    deep_draft = "drafts/2026-10-23-deep-FY26Q3.md"
    deep_text = "# 深度点评\n" + "内容" * 300
    deep_push = "research/push/2026-10-23-earnings-deep-FY26Q3.md"
    deep_files = _with_full_language_sidecars(
        {
            deep_draft: deep_text,
            "drafts/2026-10-23-deep-FY26Q3.audit.md": _sidecar_for(deep_text),
            "research/2026-10-23-deep-FY26Q3/thesis-calibration.md": "校准" * 100,
            "research/2026-10-23-deep-FY26Q3/management-delta.md": "指引" * 50,
            "research/2026-10-23-deep-FY26Q3/reconcile.md": "对账" * 50,
            "research/2026-10-23-deep-FY26Q3/reconcile.json": '{"wrong": 0, "partial": 0}',
            "research/2026-10-23-deep-FY26Q3/review.json": json.dumps(
                {
                    "verdict": "pass",
                    "summary": "ok",
                    "items": _nine_items(),
                    "must_fix": [],
                    "draft_sha256": _draft_hash(deep_text),
                }
            ),
            "research/2026-10-23-deep-FY26Q3/knowledge-revision.json": json.dumps(
                {"thesis": {"ops": [{"op": "set", "value": "x" * 40}]}}
            ),
        }
    )
    _patch_knowledge(monkeypatch, ["thesis", "debate", "drivers", "management"])

    deep_missing_push = await run_check_done(
        workflow="earnings-deep-update",
        params=deep_params,
        backend=_make_backend(deep_files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert deep_missing_push["done"] is False
    assert any("缺少推送稿" in m and deep_push in m for m in deep_missing_push["missing"])

    deep_r1 = dict(deep_files)
    deep_r1[deep_push] = push_text
    deep_r1[f"{deep_push}.language.json"] = _round1_only_language_json(push_text)
    deep_r1_res = await run_check_done(
        workflow="earnings-deep-update",
        params=deep_params,
        backend=_make_backend(deep_r1),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert deep_r1_res["done"] is False
    assert any("缺少第 2 轮" in m and deep_push in m for m in deep_r1_res["missing"])

    deep_files[deep_push] = push_text
    deep_files[f"{deep_push}.language.json"] = _language_json(push_text)
    deep_reviewed = await run_check_done(
        workflow="earnings-deep-update",
        params=deep_params,
        backend=_make_backend(deep_files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert deep_reviewed["done"] is True, deep_reviewed["missing"]


@pytest.mark.asyncio
async def test_weekly_and_earnings_calendar_push_draft_and_unreadable_start_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_knowledge(monkeypatch, [])
    push_text = "## 结论\n本周确认 3 家。\n"

    # 1. weekly-coverage-review
    weekly_params = {
        "home_dir": "dalton",
        "end": "2026-10-23",
        "coverage_path": "dalton/coverage.yaml",
    }
    weekly_push = "research/push/2026-10-23-director-weekly.md"
    weekly_base = {
        "dalton/research/weekly-2026-10-23/screen.json": json.dumps(
            {"core": [{"ticker": "META", "workspace": "Meta"}], "flagged": []}
        ),
        "dalton/research/weekly-2026-10-23/attribution.json": json.dumps({"rows": ["x" * 60]}),
        "dalton/research/weekly-2026-10-23/core-META.md": "META " * 50,
        "dalton/drafts/2026-10-16-weekly.md": "上周周会" * 100,
        "dalton/drafts/2026-10-23-weekly.md": "周会" * 300,
    }
    weekly_missing = await run_check_done(
        workflow="weekly-coverage-review",
        params=weekly_params,
        backend=_make_backend(weekly_base),
        workspace_id=None,
        thread_id="short-1",
    )
    assert weekly_missing["done"] is False
    assert any("缺少推送稿" in m and weekly_push in m for m in weekly_missing["missing"])

    weekly_r1 = {
        **weekly_base,
        weekly_push: push_text,
        f"{weekly_push}.language.json": _round1_only_language_json(push_text),
    }
    weekly_r1_res = await run_check_done(
        workflow="weekly-coverage-review",
        params=weekly_params,
        backend=_make_backend(weekly_r1),
        workspace_id=None,
        thread_id="short-1",
    )
    assert weekly_r1_res["done"] is False
    assert any("缺少第 2 轮" in m and weekly_push in m for m in weekly_r1_res["missing"])

    weekly_ok = {
        **weekly_base,
        weekly_push: push_text,
        f"{weekly_push}.language.json": _language_json(push_text),
    }
    weekly_ok_res = await run_check_done(
        workflow="weekly-coverage-review",
        params=weekly_params,
        backend=_make_backend(weekly_ok),
        workspace_id=None,
        thread_id="short-1",
    )
    assert weekly_ok_res["done"] is True, weekly_ok_res["missing"]

    # 2. dalton-earnings-calendar — the mirror + wake-signal seams answer "no
    # row" here so the push-draft gaps stay the only calendar-side missing.
    cal_path = CAL_PUSH
    cal_params = CAL_PARAMS
    _patch_calendar_mirror(monkeypatch, None)
    _patch_calendar_signal(monkeypatch, status=None)
    _patch_home_workspace(monkeypatch)

    cal_missing = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=cal_params,
        backend=_make_backend({}),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
    )
    assert cal_missing["done"] is False
    assert any("缺少推送稿" in m and cal_path in m for m in cal_missing["missing"])
    assert any("台账镜像未发布或与当前台账不一致" in m for m in cal_missing["missing"])

    cal_r1 = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=cal_params,
        backend=_make_backend(
            {
                cal_path: push_text,
                f"{cal_path}.language.json": _round1_only_language_json(push_text),
            }
        ),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
    )
    assert cal_r1["done"] is False
    assert any("缺少第 2 轮" in m and cal_path in m for m in cal_r1["missing"])

    cal_ok_files = _cal_files(
        **{
            cal_path: push_text,
            f"{cal_path}.language.json": _language_json(push_text),
        }
    )
    _patch_calendar_all_good(monkeypatch)
    cal_ok = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=cal_params,
        backend=_make_backend(cal_ok_files),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
    )
    assert cal_ok["done"] is True, cal_ok["missing"]

    # 3. Run start readable: the 5s tolerance holds — mtime = start - 3s
    # counts as current round, while mtime = start - 10s is rejected.
    # (A run id whose start is unreadable now reports the dedicated gap; its
    # own test covers that.)
    _patch_knowledge(
        monkeypatch,
        [],
        start_epochs={"conv-run-unknown": DEFAULT_START_EPOCH, "short-1": DEFAULT_START_EPOCH},
    )
    within_tolerance = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=cal_params,
        backend=_make_backend(cal_ok_files, mtimes={cal_path: DEFAULT_START_EPOCH - 3}),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
        conversation_run_id="conv-run-unknown",
    )
    assert within_tolerance["done"] is True, within_tolerance["missing"]

    outside_tolerance = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=cal_params,
        backend=_make_backend(cal_ok_files, mtimes={cal_path: DEFAULT_START_EPOCH - 10}),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
        conversation_run_id="conv-run-unknown",
    )
    assert outside_tolerance["done"] is False
    assert any(
        "早于本轮运行开始时间" in m and cal_path in m
        for m in outside_tolerance["missing"]
    )

    # 4. Both run and thread start times unreadable -> fail-closed (reports missing).
    _patch_knowledge(
        monkeypatch,
        [],
        start_epochs={"conv-run-unknown": None, "short-1": None},
    )
    unreadable_start = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=cal_params,
        backend=_make_backend(cal_ok_files),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
        conversation_run_id="conv-run-unknown",
    )
    assert unreadable_start["done"] is False
    assert any(
        "无法读取本轮运行开始时间" in m and cal_path in m
        for m in unreadable_start["missing"]
    )


@pytest.mark.asyncio
async def test_stock_move_conditional_knowledge_query_failure_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_knowledge_error(monkeypatch)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS", trigger_kind="price_move")])
    result = await run_check_done(
        workflow="dalton-stock-move", params=MOVE_PARAMS,
        backend=_make_backend(MOVE_FILES), workspace_id=WS,
    )
    assert result["done"] is False
    assert any("条件知识更新无法核对" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_filing_review_accepts_filing_or_manual_trigger_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    params = {"ticker": "META", "as_of": "2026-10-23", "form": "8-K", "accession": "123456"}
    files = {"research/2026-10-23-filing-8-K-123456.md": "审阅" * 200}
    for trigger, expect_done in (("filing", True), ("manual", True), ("earnings", False)):
        _patch_verdicts(monkeypatch, [_verdict_row("NO_CHANGE", trigger_kind=trigger)])
        result = await run_check_done(
            workflow="dalton-filing-review", params=params,
            backend=_make_backend(files), workspace_id=WS,
        )
        assert result["done"] is expect_done, (trigger, result["missing"])


DELTA_PARAMS = {"ticker": "META", "as_of": "2026-10-23"}
LAST_RUN = "research/tracker/last_run.json"


def _delta_files(material: str, *, with_note: bool) -> dict[str, str]:
    files = {
        LAST_RUN: json.dumps({"run_id": "20261023-2000", "material": material}),
        "research/tracker/updates.log": "2026-10-23 20:00 | 20261023-2000 | material=no | 无新增\n",
    }
    if with_note:
        files["research/2026-10-23-delta.md"] = "增量" * 100
    return files


@pytest.mark.asyncio
async def test_thesis_delta_material_no_without_note_is_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_knowledge(monkeypatch, [])
    _patch_verdicts(
        monkeypatch,
        [
            _verdict_row(
                "NO_CHANGE",
                trigger_kind="indicator",
                payoff={"changed": False, "reason": "none"},
            )
        ],
    )
    result = await run_check_done(
        workflow="dalton-thesis-delta", params=DELTA_PARAMS,
        backend=_make_backend(_delta_files("no", with_note=False)), workspace_id=WS,
    )
    assert result["done"] is True, result["missing"]


@pytest.mark.asyncio
async def test_thesis_delta_material_yes_needs_note_and_knowledge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_knowledge(monkeypatch, [])
    _patch_verdicts(
        monkeypatch,
        [
            _verdict_row(
                "THESIS_STRENGTHENED",
                trigger_kind="filing",
                payoff={"changed": False, "reason": "none"},
            )
        ],
    )
    result = await run_check_done(
        workflow="dalton-thesis-delta", params=DELTA_PARAMS,
        backend=_make_backend(_delta_files("yes", with_note=False)), workspace_id=WS,
    )
    missing = result["missing"]
    assert result["done"] is False
    assert any("research/2026-10-23-delta.md" in m for m in missing)
    assert any("至少需要其一" in m for m in missing)

    _patch_knowledge(monkeypatch, ["drivers"])
    result = await run_check_done(
        workflow="dalton-thesis-delta", params=DELTA_PARAMS,
        backend=_make_backend(_delta_files("yes", with_note=True)), workspace_id=WS,
    )
    assert result["done"] is True, result["missing"]

    # A lagging-model run whose only knowledge write is the new model version is done too.
    _patch_knowledge(monkeypatch, ["models"])
    result = await run_check_done(
        workflow="dalton-thesis-delta", params=DELTA_PARAMS,
        backend=_make_backend(_delta_files("yes", with_note=True)), workspace_id=WS,
    )
    assert result["done"] is True, result["missing"]


@pytest.mark.asyncio
async def test_thesis_delta_stale_or_unreadable_last_run_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _freeze_execution_day(monkeypatch, "2026-10-23")
    _patch_knowledge(monkeypatch, [])
    _patch_verdicts(
        monkeypatch,
        [_verdict_row("NO_CHANGE", payoff={"changed": False, "reason": "none"})],
    )
    from datetime import datetime as _dt

    yesterday = int(_dt.fromisoformat("2026-10-22T12:00:00+00:00").timestamp())
    stale = await run_check_done(
        workflow="dalton-thesis-delta", params=DELTA_PARAMS,
        backend=_make_backend(
            _delta_files("no", with_note=False), mtimes={LAST_RUN: yesterday}
        ),
        workspace_id=WS,
    )
    assert any("不是本轮写的" in m and LAST_RUN in m for m in stale["missing"])

    files = _delta_files("no", with_note=False)
    files[LAST_RUN] = "{not json"
    broken = await run_check_done(
        workflow="dalton-thesis-delta", params=DELTA_PARAMS,
        backend=_make_backend(files), workspace_id=WS,
    )
    assert broken["done"] is False
    assert any("条件文件不可解析" in m for m in broken["missing"])


@pytest.mark.asyncio
async def test_thesis_delta_missing_material_field_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A same-day last_run.json WITHOUT the declared material field is 无法
    核对: reading it as "condition not met" would skip the delta note and the
    knowledge check while everything else passes."""
    _patch_knowledge(monkeypatch, [])
    _patch_verdicts(
        monkeypatch,
        [
            _verdict_row(
                "NO_CHANGE",
                trigger_kind="indicator",
                payoff={"changed": False, "reason": "none"},
            )
        ],
    )
    files = _delta_files("no", with_note=False)
    files[LAST_RUN] = json.dumps({"run_id": "20261023-2000"})
    result = await run_check_done(
        workflow="dalton-thesis-delta", params=DELTA_PARAMS,
        backend=_make_backend(files), workspace_id=WS,
    )
    missing = result["missing"]
    assert result["done"] is False
    assert any("缺少字符串字段 material" in m for m in missing)
    assert any(m.startswith("条件文件缺少字符串字段 material") for m in missing)
    assert sum("缺少字符串字段 material" in m for m in missing) == 2  # artifact + knowledge


@pytest.mark.asyncio
async def test_thesis_delta_material_out_of_domain_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """material must be yes or no — any other value is unverifiable, not a
    no-requirements round; yes/no keep their two existing paths."""
    _patch_knowledge(monkeypatch, [])
    _patch_verdicts(
        monkeypatch,
        [
            _verdict_row(
                "NO_CHANGE",
                trigger_kind="indicator",
                payoff={"changed": False, "reason": "none"},
            )
        ],
    )
    files = _delta_files("maybe", with_note=False)
    result = await run_check_done(
        workflow="dalton-thesis-delta", params=DELTA_PARAMS,
        backend=_make_backend(files), workspace_id=WS,
    )
    assert result["done"] is False
    assert sum("不在允许值" in m and "material" in m for m in result["missing"]) == 2


CALL_PARAMS = {"ticker": "META", "as_of": "2026-10-23"}
CALL_DRAFT = "drafts/2026-10-23-call-META.md"


@pytest.mark.asyncio
async def test_call_gate_passed_branch_needs_current_check_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    draft = "# Conviction Call\n" + "论证" * 300
    # The gate-passed branch never consults verdicts (they come after PM approval).
    _patch_verdicts(monkeypatch, error=RuntimeError("must not be queried"))
    files = {
        CALL_DRAFT: draft,
        "drafts/2026-10-23-call-META.audit.md": _sidecar_for(draft),
        f"{CALL_DRAFT}.language.json": _language_json(draft),
    }
    result = await run_check_done(
        workflow="dalton-call", params=CALL_PARAMS,
        backend=_make_backend(files), workspace_id=WS,
    )
    assert result["done"] is True, result["missing"]

    files["drafts/2026-10-23-call-META.audit.md"] = _sidecar_for("旧稿")
    stale = await run_check_done(
        workflow="dalton-call", params=CALL_PARAMS,
        backend=_make_backend(files), workspace_id=WS,
    )
    assert any("旧草稿" in m for m in stale["missing"])


GATES_FILE = "research/2026-10-23-call.gates.json"


def _patch_run_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give a named conversation run a readable start so the window anchors."""
    monkeypatch.setattr(
        check_done_tools,
        "_run_start_epoch",
        create_autospec(
            check_done_tools._run_start_epoch,
            return_value=int(time.time()) - 3600,
        ),
    )


def _gates_entry(
    *,
    passed: bool = False,
    failed: list[dict[str, Any]] | None = None,
    actionability_after: str | None = None,
) -> dict[str, str]:
    if failed is None:
        failed = [] if passed else [{"gate": 3, "reason": "Gate 3 驱动变量缺数字化预期差"}]
    payload: dict[str, Any] = {
        "passed": passed,
        "failed_gates": failed,
        "as_of": "2026-10-23",
    }
    if actionability_after is not None:
        payload["actionability_after"] = actionability_after
    return {
        GATES_FILE: json.dumps(
            payload,
            ensure_ascii=False,
        )
    }


@pytest.mark.asyncio
async def test_call_gate_failed_round_completes_with_gates_file_and_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_run_start(monkeypatch)
    """门禁失败分支的完整签名（提示词第 1 批第 2 轮 #3）：写下的门禁结果
    文件（passed=false、failed_gates 各带原因）+ 本轮任意五词之一的
    verdict；NO_CHANGE 只是论点确实无变化时的选择。"""
    for word in ("NO_CHANGE", "THESIS_WEAKENED", "THESIS_BROKEN", "NEW_THESIS"):
        _patch_verdicts(monkeypatch, [_verdict_row(word)])
        # 门禁未过分支无论五词结论是否为 NO_CHANGE，都必须在本轮更新 thesis（降级 actionability + underwriting 赔率卡）。
        _patch_knowledge(monkeypatch, ["thesis"])
        done = await run_check_done(
            workflow="dalton-call", params=CALL_PARAMS,
            backend=_make_backend(_gates_entry()), workspace_id=WS,
        )
        assert done["done"] is True, (word, done["missing"])

    # 行没有 run_id 时（第 3 轮 #2 的严格归因）：不再退回时间窗口，本轮没有
    # verdict 就是不算完成——run_id 为空的旧行不会冒充本轮。
    _patch_verdicts(
        monkeypatch,
        [_verdict_row("NO_CHANGE", payoff={"changed": False, "reason": "none"})],
    )
    strict = await run_check_done(
        workflow="dalton-call", params=CALL_PARAMS,
        backend=_make_backend(_gates_entry()), workspace_id=WS,
        conversation_run_id="run-now",
    )
    assert strict["done"] is False
    assert any("本轮没有五词结论" in m for m in strict["missing"])
    assert not any("时间窗口" in w for w in strict["warnings"])

    # 只有在完全没取到本轮对话 run 标识时才退回时间窗口，并如实说明。
    window = await run_check_done(
        workflow="dalton-call", params=CALL_PARAMS,
        backend=_make_backend(_gates_entry()), workspace_id=WS,
    )
    assert window["done"] is True, window["missing"]
    assert any("时间窗口" in w for w in window["warnings"])


@pytest.mark.asyncio
async def test_call_gate_failed_without_gates_file_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """没有门禁结果文件也没有草稿：两个签名都没有，无法判定（第 3 轮 #1
    起先读本轮门禁文件，不存在就走草稿分支）。"""
    _patch_verdicts(
        monkeypatch,
        [_verdict_row("NO_CHANGE", payoff={"changed": False, "reason": "none"})],
    )
    result = await run_check_done(
        workflow="dalton-call", params=CALL_PARAMS,
        backend=_make_backend({}), workspace_id=WS,
    )
    assert result["done"] is False
    assert any("没有正式草稿" in m and "门禁结果文件" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_call_gate_failed_with_empty_failed_gates_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """passed=false 但 failed_gates 为空（或条目没有原因）不合契约。"""
    _patch_verdicts(
        monkeypatch,
        [_verdict_row("NO_CHANGE", payoff={"changed": False, "reason": "none"})],
    )
    result = await run_check_done(
        workflow="dalton-call", params=CALL_PARAMS,
        backend=_make_backend(_gates_entry(failed=[])), workspace_id=WS,
    )
    assert result["done"] is False
    assert any("failed_gates" in m for m in result["missing"])

    _patch_verdicts(
        monkeypatch,
        [_verdict_row("NO_CHANGE", payoff={"changed": False, "reason": "none"})],
    )
    result = await run_check_done(
        workflow="dalton-call", params=CALL_PARAMS,
        backend=_make_backend(
            _gates_entry(failed=[{"gate": 3, "reason": "  "}])
        ),
        workspace_id=WS,
    )
    assert result["done"] is False
    assert any("reason" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_call_gate_failed_ignores_last_rounds_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_run_start(monkeypatch)
    """数据库行带 run_id 时按本轮归因：上一轮的 verdict 不能完成本轮。"""
    _patch_verdicts(monkeypatch, [_verdict_row("NO_CHANGE", run_id="run-old")])
    result = await run_check_done(
        workflow="dalton-call", params=CALL_PARAMS,
        backend=_make_backend(_gates_entry()), workspace_id=WS,
        conversation_run_id="run-now",
    )
    assert result["done"] is False
    assert any("本轮门禁结果为未通过" in m and "本轮没有五词结论" in m for m in result["missing"])

    _patch_verdicts(monkeypatch, [_verdict_row("NO_CHANGE", run_id="run-now")])
    _patch_knowledge(monkeypatch, ["thesis"])
    result = await run_check_done(
        workflow="dalton-call", params=CALL_PARAMS,
        backend=_make_backend(_gates_entry()), workspace_id=WS,
        conversation_run_id="run-now",
    )
    assert result["done"] is True, result["missing"]
    # 按本轮 run_id 归因时不出现时间窗口的说明。
    assert not any("时间窗口" in w for w in result["warnings"])


@pytest.mark.asyncio
async def test_call_gate_failed_non_no_change_verdict_requires_thesis_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_run_start(monkeypatch)
    """门禁未过分支（无论 NO_CHANGE 还是非 NO_CHANGE）：thesis 必须在本轮有更新（写入降级后的 actionability 与 underwriting 赔率卡）。"""
    for word in ("NO_CHANGE", "THESIS_WEAKENED"):
        _patch_verdicts(monkeypatch, [_verdict_row(word, run_id="run-now")])
        _patch_knowledge(monkeypatch, [])
        result = await run_check_done(
            workflow="dalton-call", params=CALL_PARAMS,
            backend=_make_backend(_gates_entry()), workspace_id=WS,
            conversation_run_id="run-now",
        )
        assert result["done"] is False
        assert any("thesis" in m for m in result["missing"])

        _patch_knowledge(monkeypatch, ["thesis"])
        result = await run_check_done(
            workflow="dalton-call", params=CALL_PARAMS,
            backend=_make_backend(_gates_entry()), workspace_id=WS,
            conversation_run_id="run-now",
        )
        assert result["done"] is True, result["missing"]


@pytest.mark.asyncio
async def test_call_gate_failed_accepts_v1_thesis_without_v2_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """工作区数据库里存量 thesis 仍是纯第 1 版（_resolve_schema_version==1 且不含 v2 字段）时，
    门禁未过、五词结论为 NO_CHANGE 且门禁结果文件写明合法的 actionability_after 时不强制升到 v2；
    缺 actionability_after、取值非法、混入 v2 字段、空对象 {}、或数据库无有效 thesis 时均不豁免。"""
    from src.dalton.database import knowledge as db_knowledge

    _patch_run_start(monkeypatch)
    real_latest_valid = db_knowledge.latest_valid_version
    v1_thesis_row = {
        "version_no": 1,
        "schema_valid": True,
        "content": {
            "schema_version": 1,
            "ticker": "META",
            "as_of": "2026-10-01",
            "house_view": {"stance": "long", "conviction": "medium", "summary": "v1 存量观点"},
        },
    }
    monkeypatch.setattr(
        db_knowledge,
        "latest_valid_version",
        create_autospec(real_latest_valid, return_value=v1_thesis_row),
    )

    _patch_verdicts(monkeypatch, [_verdict_row("NO_CHANGE", run_id="run-now")])
    _patch_knowledge(monkeypatch, [])
    # 1) 纯 v1 + NO_CHANGE + 合法 actionability_after -> 豁免成立
    no_change_res = await run_check_done(
        workflow="dalton-call",
        params=CALL_PARAMS,
        backend=_make_backend(_gates_entry(actionability_after="wait_evidence")),
        workspace_id=WS,
        conversation_run_id="run-now",
    )
    assert no_change_res["done"] is True, no_change_res["missing"]

    # 2) 纯 v1 + NO_CHANGE 但门禁结果文件缺 actionability_after 或取值非法 -> 拒绝
    for bad_after in (None, "act_now", "hold"):
        bad_after_res = await run_check_done(
            workflow="dalton-call",
            params=CALL_PARAMS,
            backend=_make_backend(_gates_entry(actionability_after=bad_after)),
            workspace_id=WS,
            conversation_run_id="run-now",
        )
        assert bad_after_res["done"] is False
        assert any("actionability_after" in m for m in bad_after_res["missing"])

    # 3) 非 NO_CHANGE 时，即使存量是纯 v1 且写了 actionability_after，也必须更新 thesis
    _patch_verdicts(monkeypatch, [_verdict_row("THESIS_WEAKENED", run_id="run-now")])
    _patch_knowledge(monkeypatch, [])
    weakened_res = await run_check_done(
        workflow="dalton-call",
        params=CALL_PARAMS,
        backend=_make_backend(_gates_entry(actionability_after="wait_evidence")),
        workspace_id=WS,
        conversation_run_id="run-now",
    )
    assert weakened_res["done"] is False
    assert any("thesis" in m for m in weakened_res["missing"])

    # 4) 空对象 {}、混入 house_view.actionability 的文档、以及 v2 文档均不豁免
    _patch_verdicts(monkeypatch, [_verdict_row("NO_CHANGE", run_id="run-now")])
    for non_v1_content in (
        {},
        {
            "schema_version": 1,
            "ticker": "META",
            "as_of": "2026-10-01",
            "house_view": {
                "stance": "long",
                "conviction": "medium",
                "actionability": "wait_evidence",
                "summary": "混入 v2 字段",
            },
        },
        {
            "schema_version": 2,
            "ticker": "META",
            "as_of": "2026-10-01",
            "house_view": {"stance": "long", "conviction": "medium", "summary": "v2 观点"},
            "underwriting": {"scenario_version": 1},
        },
    ):
        monkeypatch.setattr(
            db_knowledge,
            "latest_valid_version",
            create_autospec(
                real_latest_valid,
                return_value={"version_no": 1, "schema_valid": True, "content": non_v1_content},
            ),
        )
        non_v1_res = await run_check_done(
            workflow="dalton-call",
            params=CALL_PARAMS,
            backend=_make_backend(
                {
                    **_gates_entry(actionability_after="wait_evidence"),
                    "data/thesis.json": json.dumps(non_v1_content, ensure_ascii=False),
                }
            ),
            workspace_id=WS,
            conversation_run_id="run-now",
        )
        assert non_v1_res["done"] is False
        assert any("thesis" in m for m in non_v1_res["missing"])

    # 5) 数据库里没有有效 thesis 时（即使磁盘上有 data/thesis.json），也不回退读文件豁免
    monkeypatch.setattr(
        db_knowledge,
        "latest_valid_version",
        create_autospec(real_latest_valid, return_value=None),
    )
    no_db_res = await run_check_done(
        workflow="dalton-call",
        params=CALL_PARAMS,
        backend=_make_backend(
            {
                **_gates_entry(actionability_after="wait_evidence"),
                "data/thesis.json": json.dumps(v1_thesis_row["content"], ensure_ascii=False),
            }
        ),
        workspace_id=WS,
        conversation_run_id="run-now",
    )
    assert no_db_res["done"] is False
    assert any("thesis" in m for m in no_db_res["missing"])


@pytest.mark.asyncio
async def test_call_gate_failed_verdict_db_error_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_verdicts(monkeypatch, error=RuntimeError("db down"))
    dead = await run_check_done(
        workflow="dalton-call", params=CALL_PARAMS,
        backend=_make_backend(_gates_entry()), workspace_id=WS,
    )
    assert dead["done"] is False
    assert any("数据库查询失败" in m for m in dead["missing"])


@pytest.mark.asyncio
async def test_call_this_round_failed_gates_win_over_a_leftover_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第 3 轮 #1/#3：同一天先有一份旧草稿、本轮门禁 passed=false——失败
    分支说了算（遗留草稿被无视），没写 verdict、没更新 thesis 就不能完成。"""
    _patch_run_start(monkeypatch)
    old_draft = "# Conviction Call\n" + "旧稿" * 300
    files = {CALL_DRAFT: old_draft, **_gates_entry()}
    # 草稿是旧一轮写的（mtime 在本轮窗口之外）。
    _patch_verdicts(monkeypatch, [])
    _patch_knowledge(monkeypatch, [])
    result = await run_check_done(
        workflow="dalton-call", params=CALL_PARAMS,
        backend=_make_backend(files, mtimes={CALL_DRAFT: 1_700_000_000}),
        workspace_id=WS,
    )
    assert result["done"] is False
    # 判定的是失败分支的缺口（本轮没有 verdict），不是草稿分支的旧稿缺口。
    assert any("本轮门禁结果为未通过" in m and "本轮没有五词结论" in m for m in result["missing"])
    assert not any("不是本轮写下的" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_call_stale_gates_file_does_not_count_as_this_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第 3 轮 #1/#3：门禁结果文件是旧文件（mtime 在本轮窗口外）时不算本
    轮结果——落回草稿分支，旧草稿同样不能完成。"""
    _patch_run_start(monkeypatch)
    old_draft = "# Conviction Call\n" + "旧稿" * 300
    files = {CALL_DRAFT: old_draft, **_gates_entry()}
    _patch_verdicts(
        monkeypatch,
        [_verdict_row("NO_CHANGE", payoff={"changed": False, "reason": "none"})],
    )
    result = await run_check_done(
        workflow="dalton-call", params=CALL_PARAMS,
        backend=_make_backend(
            files, mtimes={GATES_FILE: 1_700_000_000, CALL_DRAFT: 1_700_000_000}
        ),
        workspace_id=WS,
    )
    assert result["done"] is False
    # 旧门禁文件被无视：走草稿分支，报的是草稿缺本轮签名（或旧稿）。
    assert any(
        ("不是本轮写下的" in m or "没有正式草稿" in m) for m in result["missing"]
    )
    assert not any("本轮门禁结果为未通过" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_call_gates_passed_this_round_demands_a_fresh_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第 3 轮 #1：本轮门禁 passed=true 走草稿分支，且草稿必须是本轮写的
    ——旧稿不能借着本轮的门禁结果完成。"""
    _patch_run_start(monkeypatch)
    old_draft = "# Conviction Call\n" + "旧稿" * 300
    files = {CALL_DRAFT: old_draft, **_gates_entry(passed=True)}
    _patch_verdicts(monkeypatch, [])
    result = await run_check_done(
        workflow="dalton-call", params=CALL_PARAMS,
        backend=_make_backend(files, mtimes={CALL_DRAFT: 1_700_000_000}),
        workspace_id=WS,
    )
    assert result["done"] is False
    assert any("不是本轮写下的" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_call_draft_with_unreadable_mtime_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第 4 轮 #1：草稿的 mtime 读不到时不能失败放行——与门禁文件的新鲜度
   检查同口径，返回 missing（无法确认草稿是本轮写的）。"""
    _patch_run_start(monkeypatch)
    draft = "# Conviction Call\n" + "内容" * 300
    files = {CALL_DRAFT: draft, **_gates_entry(passed=True)}
    _patch_verdicts(monkeypatch, [])

    real_file_info = check_done_tools._file_info

    async def _draft_mtime_unreadable(backend: Any, path: str) -> Any:
        if path == CALL_DRAFT:
            # 文件在、读得出内容，但 stat 给不出修改时间（_file_info 的
            # mtime_epoch=None 契约）。
            return check_done_tools._FileInfo(
                exists=True, size=len(draft.encode("utf-8")), text=None, mtime_epoch=None
            )
        return await real_file_info(backend, path)

    monkeypatch.setattr(
        check_done_tools,
        "_file_info",
        create_autospec(
            check_done_tools._file_info, side_effect=_draft_mtime_unreadable
        ),
    )
    result = await run_check_done(
        workflow="dalton-call", params=CALL_PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
    )
    assert result["done"] is False
    assert any("无法确认草稿是本轮写的" in m for m in result["missing"])
    # 不是"旧稿"分支（mtime 明确过期），而是读不到的 fail-closed 分支。
    assert not any("不是本轮写下的" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_call_probe_failure_is_not_confirmed_absence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dead sandbox (reads raise, commands fail with no probe marker) must
    not read as "no draft": the gate's absent branch would then clear on a
    same-day NO_CHANGE verdict and report done."""
    _patch_verdicts(
        monkeypatch,
        [_verdict_row("NO_CHANGE", payoff={"changed": False, "reason": "none"})],
    )
    result = await run_check_done(
        workflow="dalton-call", params=CALL_PARAMS,
        backend=_make_backend({}, read_error=True, execute_error=True),
        workspace_id=WS,
    )
    assert result["done"] is False
    assert any("读取出错" in m and "无法判定门禁结果" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_call_empty_file_with_dead_probe_is_not_absence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An EMPTY draft reads as None without raising (the read layer answers
    None for empty files, files.py): a None read is not proof of absence,
    so with the probe dead (exit 1, no marker) the gate cannot be decided
    and a same-day NO_CHANGE must not clear it."""
    _patch_verdicts(
        monkeypatch,
        [_verdict_row("NO_CHANGE", payoff={"changed": False, "reason": "none"})],
    )
    result = await run_check_done(
        workflow="dalton-call", params=CALL_PARAMS,
        backend=_make_backend({CALL_DRAFT: ""}, execute_error=True),
        workspace_id=WS,
    )
    assert result["done"] is False
    assert any("读取出错" in m and "无法判定门禁结果" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_call_decode_failure_with_dead_probe_is_not_absence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A UTF-8 decode failure reads as None the same way — existence stays
    unknown, never the absent branch."""
    _patch_verdicts(
        monkeypatch,
        [_verdict_row("NO_CHANGE", payoff={"changed": False, "reason": "none"})],
    )
    backend = _make_backend(
        {CALL_DRAFT: "# Conviction Call\n" + "论证" * 300},
        execute_error=True,
        read_none_paths={CALL_DRAFT},
    )
    result = await run_check_done(
        workflow="dalton-call", params=CALL_PARAMS,
        backend=backend,
        workspace_id=WS,
    )
    assert result["done"] is False
    assert any("读取出错" in m and "无法判定门禁结果" in m for m in result["missing"])


# dalton-call's real publish naming: the DRAFT carries the date, the slug
# does not — the contract's draft_path (not the slug) names draft + sidecars,
# and the slug only builds the archive path.
PUB_PARAMS = {
    "draft_path": "drafts/2026-10-23-call-META.md",
    "slug": "call-META",
    "as_of": "2026-10-23",
}
PUB_DRAFT = PUB_PARAMS["draft_path"]
PUB_ANNOTATED = "drafts/2026-10-23-call-META.annotated.md"


def _publish_files() -> dict[str, str]:
    draft = "# Conviction Call\n" + "论证" * 200
    files = {
        PUB_DRAFT: draft,
        "drafts/2026-10-23-call-META.audit.md": _sidecar_for(draft),
        f"{PUB_DRAFT}.language.json": _language_json(draft),
        PUB_ANNOTATED: "标注" * 50,
    }
    return _with_full_language_sidecars(files)


def test_same_workspace_path_requires_full_match() -> None:
    """The awaiting_pm draft match joins both spellings onto the workspace
    root FIRST and normpath's after, so /root/../root/drafts/x.md is the
    same file as drafts/x.md — while a path that merely ends the same, or
    escapes the workspace, stays a different file (the old suffix compare
    let archive/drafts/x.md stand in for drafts/x.md)."""
    same = check_done_tools._same_workspace_path
    root = "/workspaces/META"
    # Every spelling of THE file matches…
    assert same("drafts/x.md", "drafts/x.md", root)
    assert same("./drafts/x.md", "drafts/x.md", root)
    assert same(f"{root}/drafts/x.md", "drafts/x.md", root)
    assert same(f"{root}/../META/drafts/x.md", "drafts/x.md", root)
    assert same("./drafts/x.md", f"{root}/drafts/x.md", root)
    assert same("drafts/../drafts/x.md", "drafts/x.md", root)
    # …and a path that merely ends the same, or escapes the workspace, does not.
    assert not same("archive/drafts/x.md", "drafts/x.md", root)
    assert not same("../Other/drafts/x.md", "drafts/x.md", root)
    assert not same("/elsewhere/drafts/x.md", "drafts/x.md", root)
    assert not same(None, "drafts/x.md", root)


@pytest.mark.asyncio
async def test_publish_done_when_published_or_awaiting_pm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = _publish_files()
    # A real publish_report archive: the draft with the publication banner
    # prepended (different hash), never edited again. It carries no language
    # sidecar of its own — its review is the draft's.
    from src.dalton.publish.files import prepend_publication_banner

    files["published/2026-10-23-call-META.md"] = prepend_publication_banner(
        files[PUB_DRAFT],
        title="Conviction Call",
        kind="conviction_call",
        published_date="2026-10-23",
        approver_user_id="user-1",
        approved_at="2026-10-23T00:00:00Z",
        reviewer_model="gpt-6.1-sol-oauth",
        reviewer_family="openai",
        publication_id="pr-1",
    )
    _patch_pending(monkeypatch, error=RuntimeError("must not be queried"))
    published = await run_check_done(
        workflow="dalton-publish", params=PUB_PARAMS,
        backend=_make_backend(files), workspace_id=WS, user_id="user-1",
    )
    assert published["done"] is True, published["missing"]

    _patch_pending(monkeypatch, [_pending_row("./drafts/2026-10-23-call-META.md")])
    awaiting = await run_check_done(
        workflow="dalton-publish", params=PUB_PARAMS,
        backend=_make_backend(_publish_files()), workspace_id=WS, user_id="user-1",
    )
    assert awaiting["done"] is True, awaiting["missing"]

    # The same request spelled absolutely inside the workspace still matches.
    backend = _make_backend(_publish_files())
    backend.workspace_dir = "/workspaces/ws-1"
    _patch_pending(monkeypatch, [_pending_row("/workspaces/ws-1/drafts/2026-10-23-call-META.md")])
    absolute = await run_check_done(
        workflow="dalton-publish", params=PUB_PARAMS,
        backend=backend, workspace_id=WS, user_id="user-1",
    )
    assert absolute["done"] is True, absolute["missing"]


@pytest.mark.asyncio
async def test_publish_awaiting_pm_found_for_colleague_initiator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A colleague-initiated publish is owned by the workspace owner; the
    closing check still finds its awaiting_pm request when the colleague (not
    the owner) runs dalton_check_done."""
    _patch_pending(monkeypatch, [_pending_row(PUB_DRAFT, user_id="pm-owner-1")])
    colleague_done = await run_check_done(
        workflow="dalton-publish", params=PUB_PARAMS,
        backend=_make_backend(_publish_files()), workspace_id=WS,
        user_id="colleague-1",
    )
    assert colleague_done["done"] is True, colleague_done["missing"]


@pytest.mark.asyncio
async def test_publish_awaiting_pm_stale_draft_hash_is_not_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round-2 decision E: an awaiting_pm request only counts while the draft
    on disk still hashes to what its audit covered — a stale request (or one
    without a recorded hash) is a gap, not a pass."""
    stale = _pending_row(PUB_DRAFT, audit={"draft_sha256": "0" * 64})
    _patch_pending(monkeypatch, [stale])
    stale_done = await run_check_done(
        workflow="dalton-publish", params=PUB_PARAMS,
        backend=_make_backend(_publish_files()), workspace_id=WS,
        user_id="user-1",
    )
    assert stale_done["done"] is False
    assert any("旧草稿" in m for m in stale_done["missing"])

    hashless = _pending_row(PUB_DRAFT, audit={})
    _patch_pending(monkeypatch, [hashless])
    hashless_done = await run_check_done(
        workflow="dalton-publish", params=PUB_PARAMS,
        backend=_make_backend(_publish_files()), workspace_id=WS,
        user_id="user-1",
    )
    assert hashless_done["done"] is False
    assert any("旧草稿" in m for m in hashless_done["missing"])


@pytest.mark.asyncio
async def test_publish_gaps_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    # Another workspace's request for the same path does not count.
    _patch_pending(monkeypatch, [_pending_row(PUB_DRAFT, workspace_id="ws-other")])
    foreign = await run_check_done(
        workflow="dalton-publish", params=PUB_PARAMS,
        backend=_make_backend(_publish_files()), workspace_id=WS, user_id="user-1",
    )
    assert any("awaiting_pm 发布请求" in m for m in foreign["missing"])

    # A request whose draft_path merely ENDS the same (the old suffix match)
    # is a different file.
    _patch_pending(monkeypatch, [_pending_row("archive/drafts/2026-10-23-call-META.md")])
    suffixed = await run_check_done(
        workflow="dalton-publish", params=PUB_PARAMS,
        backend=_make_backend(_publish_files()), workspace_id=WS, user_id="user-1",
    )
    assert any("awaiting_pm 发布请求" in m for m in suffixed["missing"])

    _patch_pending(monkeypatch, error=RuntimeError("db down"))
    dead = await run_check_done(
        workflow="dalton-publish", params=PUB_PARAMS,
        backend=_make_backend(_publish_files()), workspace_id=WS, user_id="user-1",
    )
    assert any("awaiting_pm 查询失败" in m for m in dead["missing"])

    files = _publish_files()
    del files[PUB_ANNOTATED]
    _patch_pending(monkeypatch, [_pending_row(PUB_DRAFT)])
    no_annotated = await run_check_done(
        workflow="dalton-publish", params=PUB_PARAMS,
        backend=_make_backend(files), workspace_id=WS, user_id="user-1",
    )
    assert any("2026-10-23-call-META.annotated.md" in m for m in no_annotated["missing"])


@pytest.mark.asyncio
async def test_publish_without_draft_path_param_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """slug no longer names the draft: a caller passing only slug+as_of has
    not said which draft it published — a required param gap, fail-closed."""
    _patch_pending(monkeypatch, error=RuntimeError("must not be queried"))
    result = await run_check_done(
        workflow="dalton-publish",
        params={"slug": "call-META", "as_of": "2026-10-23"},
        backend=_make_backend(_publish_files()), workspace_id=WS, user_id="user-1",
    )
    assert result["done"] is False
    assert any("缺少必需参数 'draft_path'" in m for m in result["missing"])


def _patch_pending(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, Any]] | None = None,
    error: Exception | None = None,
) -> None:
    from src.dalton.database import publications as publications_db

    listed = create_autospec(_REAL_LIST_PENDING)

    async def _rows(workspace_id: str, status: str = "awaiting_pm") -> list[dict[str, Any]]:
        if error is not None:
            raise error
        assert status == "awaiting_pm"
        return rows or []

    listed.side_effect = _rows
    monkeypatch.setattr(publications_db, "list_pending_for_workspace", listed)


def _pending_row(
    draft_path: str,
    workspace_id: str = WS,
    user_id: str = "user-1",
    audit: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if audit is None:
        # The awaiting_pm gate (round-2 decision E): a request counts only
        # while its audit covered the CURRENT draft on disk.
        draft = _publish_files()[PUB_DRAFT]
        audit = {"draft_sha256": hashlib.sha256(draft.encode("utf-8")).hexdigest()}
    return {
        "publish_request_id": "pr-1",
        "user_id": user_id,
        "workspace_id": workspace_id,
        "slug": "call-META",
        "draft_path": draft_path,
        "status": "awaiting_pm",
        "audit": audit,
    }


# --- dalton-earnings-calendar mirror & wake-signal seams (calendar-publish) ---

CAL_LEDGER_PATH = "dalton/earnings-calendar.json"
CAL_PARAMS = {"as_of": "2026-10-23"}
CAL_PUSH = "research/push/2026-10-23-earnings-calendar.md"


def _cal_ledger() -> dict[str, Any]:
    """A minimal valid earnings-calendar ledger (real shape per SKILL.md)."""
    return {
        "updated": "2026-10-23",
        "entries": {
            "META": {
                "name": "Meta Platforms",
                "status": "confirmed",
                "date": "2026-10-28",
                "date_status": "confirmed",
                "quarter": "FY26Q3",
            },
            "GOOGL": {
                "name": "Alphabet",
                "status": "pending",
                "tentative_date": "2026-11-05",
            },
        },
        "reported": [{"ticker": "MSFT", "quarter": "FY26Q2", "date": "2026-07-29"}],
    }


def _cal_files(**extra: str) -> dict[str, str]:
    push_text = "## 财报日历周报\n本周确认 2 家。\n"
    scan_lines = "\n".join(
        [
            json.dumps(
                {
                    "ticker": "META",
                    "name": "Meta Platforms",
                    "status": "confirmed",
                    "earnings_date": "2026-10-28",
                    "timing": "AMC",
                    "quarter_label": "FY26Q3",
                    "confidence": "high",
                    "source_url": "https://investor.atmeta.com/",
                    "evidence": "IR release",
                    "notes": "官方确认",
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "ticker": "GOOGL",
                    "name": "Alphabet",
                    "status": "pending",
                    "earnings_date": "2026-11-05",
                    "timing": "AMC",
                    "quarter_label": "FY26Q3",
                    "confidence": "estimated",
                    "source_url": "",
                    "evidence": "FMP",
                    "notes": "待确认（FMP 候选日期）",
                },
                ensure_ascii=False,
            ),
        ]
    ) + "\n"
    files = {
        "dalton/research/earnings-scan-2026-10-23.jsonl": scan_lines,
        CAL_LEDGER_PATH: json.dumps(_cal_ledger(), ensure_ascii=False),
        CAL_PUSH: push_text,
        f"{CAL_PUSH}.language.json": _language_json(push_text),
    }
    files.update(extra)
    return files


def _patch_calendar_mirror(
    monkeypatch: pytest.MonkeyPatch,
    ledger: dict[str, Any] | None = None,
    *,
    published_at: datetime | None = None,
    error: Exception | None = None,
) -> None:
    """Serve ``dalton_earnings_calendar_mirror`` rows; ``ledger=None`` means no row.

    The stored ledger is the VALIDATED form (what the service upserts), with
    key order shuffled — jsonb does not preserve it, so the check must compare
    canonically, never by dict equality."""
    from src.dalton.database import coverage as coverage_db

    if ledger is not None:
        validated = _REAL_VALIDATE_LEDGER(ledger)
        stored = dict(reversed(list(validated.items())))
        row: dict[str, Any] | None = {
            "user_id": "user-1",
            "ledger": stored,
            "published_at": published_at or datetime.now(timezone.utc),
        }
    else:
        row = None
    fetched = create_autospec(_REAL_GET_MIRROR)

    async def _get(user_id: str) -> dict[str, Any] | None:
        if error is not None:
            raise error
        return row

    fetched.side_effect = _get
    monkeypatch.setattr(coverage_db, "get_earnings_calendar_mirror", fetched)


def _patch_calendar_signal(
    monkeypatch: pytest.MonkeyPatch,
    *,
    status: str | None = None,
    error: Exception | None = None,
) -> Any:
    """Answer ``weekly:<ISO week>`` calendar-signal lookups; returns the mock
    so a test can inspect which week keys were actually queried.

    ``status=None`` answers "no such signal row" (nothing woke this week);
    any other value is the row's lifecycle status."""
    from src.dalton.database import watch as watch_db

    fetched = create_autospec(_REAL_GET_SIGNAL)

    async def _get(workspace_id: str, probe: str, signal_key: str) -> dict[str, Any] | None:
        if error is not None:
            raise error
        assert probe == "calendar"
        if status is None:
            return None
        now = datetime.now(timezone.utc)
        row = {
            "signal_id": "sig-1",
            "workspace_id": workspace_id,
            "ticker": None,
            "probe": probe,
            "signal_key": signal_key,
            "priority": "P1",
            "summary": "覆盖池财报日历周度刷新",
            "payload": {},
            "detected_at": now,
            "woken_execution_id": None,
            "woken_at": None,
            "resolved_at": None,
            "expired_at": None,
        }
        if status == "resolved":
            row["resolved_at"] = now
        elif status == "woken":
            row["woken_execution_id"] = "exec-1"
            row["woken_at"] = now
        elif status == "expired":
            row["expired_at"] = now
        return watch_db._with_signal_status(row)

    fetched.side_effect = _get
    monkeypatch.setattr(watch_db, "get_signal_by_key", fetched)
    return fetched


def _patch_home_workspace(
    monkeypatch: pytest.MonkeyPatch,
    home_ws_id: str = "11111111-1111-1111-1111-111111111111",
) -> None:
    from src.dalton import auth as dalton_auth

    resolved = create_autospec(_REAL_RESOLVE_HOME)

    async def _resolve(user_id: str) -> str:
        return home_ws_id

    resolved.side_effect = _resolve
    monkeypatch.setattr(dalton_auth, "resolve_caller_home_workspace_id", resolved)


def _patch_calendar_all_good(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mirror published this round with the current ledger; no wake signal."""
    _patch_calendar_mirror(monkeypatch, _cal_ledger())
    _patch_calendar_signal(monkeypatch, status=None)
    _patch_home_workspace(monkeypatch)


# ------------------------------------------------- language_review closing rule


@pytest.mark.asyncio
async def test_language_review_missing_round2_is_a_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = _full_files()
    doc = json.loads(files[f"{DRAFT}.language.json"])
    doc["rounds"] = [doc["rounds"][0]]  # round 1 only
    files[f"{DRAFT}.language.json"] = json.dumps(doc, ensure_ascii=False)
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"]
    assert any("缺少第 2 轮" in m and "check_language" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_language_review_stale_round2_hash_is_a_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = _full_files()
    doc = json.loads(files[f"{DRAFT}.language.json"])
    # Round 2 reviewed an older draft: neither the current draft's hash nor
    # the review-pass hash (which equals the current draft's here).
    doc["rounds"][1]["draft_sha256"] = _draft_hash("旧得多的稿子")
    files[f"{DRAFT}.language.json"] = json.dumps(doc, ensure_ascii=False)
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"]
    assert any("第 2 轮语言审查针对的是旧草稿" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_language_review_passes_when_round2_matches_the_review_pass_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first disjunct: round 2 recorded the hash the review passed on —
    here the file was edited after that pass, so the review check itself
    fails, but the language review must not add its own gap."""
    files = _full_files()
    draft_text = files[DRAFT]
    review_sha = _draft_hash(draft_text)
    doc = json.loads(files[f"{DRAFT}.language.json"])
    doc["rounds"][1]["draft_sha256"] = review_sha
    files[f"{DRAFT}.language.json"] = json.dumps(doc, ensure_ascii=False)
    # The draft changed after the pass: current hash differs from review_sha.
    files[DRAFT] = draft_text + "\n事后改动。\n"
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"]
    assert any("审稿针对的是旧草稿" in m for m in result["missing"])
    assert not any("语言审查" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_language_review_unreadable_sidecar_is_missing_not_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sidecar the read layer answers None for (decode failure) while the
    shell probe sees it present: 无法核对, never a pass."""
    files = _full_files()
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files, read_none_paths={f"{DRAFT}.language.json"}),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"]
    assert any("无法核对" in m and "language.json" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_language_review_enumerates_the_runs_reviewable_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Files the run's dispatches reported writing are checked through the
    scope rule: research notes and drafts owe their own two rounds; json/xlsx
    and scraped-data paths don't."""
    files = _full_files()
    # A writer dispatch in the same run's journal reporting its outputs.
    files[".agents/threads/short-1/workflows/task-run-1/journal/取证.json"] = json.dumps(
        {
            "label": "行业支线",
            "dispatches": [
                {
                    "label": "行业支线",
                    "status": "ok",
                    "seq": 3,
                    "recorded_at": 1.0,
                    "result": {
                        "files": [
                            "research/2026-10-23-ic/industry.md",
                            "./research/2026-10-23-ic/lenses.json",
                            "research/2026-10-23-ic/data/raw.md",
                            "drafts/2026-10-23-background.md",
                        ],
                        "summary": "done",
                    },
                }
            ],
        },
        ensure_ascii=False,
    )
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    # industry.md has no language record at all; background.md's is stale.
    files.pop("research/2026-10-23-ic/industry.md.language.json", None)
    files["drafts/2026-10-23-background.md"] = "背景" * 200
    doc = json.loads(_language_json("旧背景" * 200))
    files["drafts/2026-10-23-background.md.language.json"] = json.dumps(doc, ensure_ascii=False)

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    missing = result["missing"]
    assert not result["done"]
    assert any(
        "industry.md.language.json" in m and "缺少语言审查记录" in m for m in missing
    )
    assert any(
        "2026-10-23-background.md" in m and "旧草稿" in m for m in missing
    )
    # The machine files reported by the same dispatch are not checked.
    assert not any("lenses.json" in m or "data/raw.md" in m for m in missing)


@pytest.mark.asyncio
async def test_language_review_enumerated_run_passes_when_every_file_carries_rounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = _full_files()
    files[".agents/threads/short-1/workflows/task-run-1/journal/取证.json"] = json.dumps(
        {
            "label": "行业支线",
            "dispatches": [
                {
                    "label": "行业支线",
                    "status": "ok",
                    "seq": 3,
                    "recorded_at": 1.0,
                    "result": {
                        "files": ["research/2026-10-23-ic/industry.md|" + "e" * 64],
                        "summary": "done",
                    },
                }
            ],
        },
        ensure_ascii=False,
    )
    files["research/2026-10-23-ic/industry.md.language.json"] = _language_json(
        files["research/2026-10-23-ic/industry.md"]
    )
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert result["done"], result["missing"]


# ------------------------------- round-4: same-name run, scan, glob counting


@pytest.mark.asyncio
async def test_unrelated_crashed_run_does_not_block_manual_language_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A leftover run directory from another (crashed, status-less) workflow
    on the thread must not fail the language check of a skill closing without
    run_id: with no run of THIS workflow, the manual path decides. Preview
    carries no review stage, so the language check is what could block."""
    files = _preview_files()
    files[".agents/threads/short-1/workflows/task-crashed/workflow.js"] = "// other workflow"
    _patch_knowledge(monkeypatch, ["drivers", "debate"])
    _patch_verdicts(monkeypatch, [_verdict_row("NO_CHANGE", trigger_kind="earnings")])

    result = await run_check_done(
        workflow="dalton-earnings-preview",
        params=PREVIEW_PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert result["done"], result["missing"]
    assert not any("未结束的 workflow run" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_same_name_run_is_enumerated_despite_a_crashed_neighbour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a finished same-name run present, its journal drives enumeration
    even when a crashed neighbour directory also sits on the thread."""
    files = _full_files()
    files[".agents/threads/short-1/workflows/task-crashed/workflow.js"] = "// other workflow"
    files[".agents/threads/short-1/workflows/task-run-1/journal/取证.json"] = json.dumps(
        {
            "label": "行业支线",
            "dispatches": [
                {
                    "label": "行业支线",
                    "status": "ok",
                    "seq": 3,
                    "recorded_at": 1.0,
                    "result": {"files": ["research/2026-10-23-ic/industry.md"], "summary": "d"},
                }
            ],
        },
        ensure_ascii=False,
    )
    files.pop("research/2026-10-23-ic/industry.md.language.json", None)
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"]
    # The journal layer ran (the gap names the unreviewed note); the crashed
    # neighbour may still cost the REVIEW stage its own missing entry, which
    # is that check's rule, not the language check's.
    assert any("industry.md.language.json" in m for m in result["missing"])
    assert any("industry.md" in m and "缺少语言审查记录" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_window_scan_catches_files_the_dispatches_never_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hand-written note the manual flow never echoed anywhere is still
    caught by the deterministic mtime scan — and an out-of-window file is not."""
    files = _manual_files()
    fresh = "research/2026-10-23-ic/hand-note.md"
    stale = "research/2026-10-23-ic/old-note.md"
    files[fresh] = "手写笔记" * 50
    files[stale] = "上周的笔记" * 50
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    # Manual window: the as_of day (2026-10-23) at UTC midnight. The fresh
    # note keeps the backend's default mtime (now); the stale one is a day
    # older than the window start.
    result = await run_check_done(
        workflow="initial-coverage",
        params=MANUAL_PARAMS,
        backend=_make_backend(files, mtimes={stale: 1774000000}),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"]
    assert any(f"{fresh}.language.json" in m and "缺少语言审查记录" in m for m in result["missing"])
    assert not any(stale in m for m in result["missing"])


@pytest.mark.asyncio
async def test_run_language_scan_covers_main_agent_notes_not_machine_packets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run path KEEPS the mtime scan (audit r1 #5): the dispatch list is
    not a complete write ledger, so a formal note the MAIN agent wrote outside
    the contract (research/final-note.md, never dispatched) is still pulled
    into review — while machine collection packets stay out of scope (the
    round-1 tracker exclusion, kept)."""
    files = _preview_files()
    run_dir = ".agents/threads/short-1/workflows/task-run-8"
    files[f"{run_dir}/status.json"] = json.dumps(
        {"run_id": "task-run-8", "name": "dalton-earnings-preview", "status": "completed", "updated_at": 50.0}
    )
    files[f"{run_dir}/journal/成稿.json"] = json.dumps(
        {
            "label": "成稿",
            "dispatches": [
                {
                    "label": "成稿",
                    "status": "ok",
                    "seq": 1,
                    "recorded_at": time.time() - 3600,
                    "result": {"files": [PREVIEW_DRAFT]},
                }
            ],
        },
        ensure_ascii=False,
    )
    # In-window, reviewable, never reported by any dispatch and not declared:
    # the main agent's own note owes review.
    files["research/final-note.md"] = "主代理另写的正式稿" * 60
    # In-window and reviewable-looking, but a machine collection packet.
    files["research/tracker/20261023-0100/packet.md"] = "机器采集包" * 60
    _patch_knowledge(monkeypatch, ["drivers", "debate"])
    _patch_verdicts(monkeypatch, [_verdict_row("NO_CHANGE", trigger_kind="earnings")])

    result = await run_check_done(
        workflow="dalton-earnings-preview",
        params=PREVIEW_PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"], result["missing"]
    assert any(
        "research/final-note.md" in m and "缺少语言审查记录" in m for m in result["missing"]
    )
    assert not any("packet.md" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_window_scan_failure_is_missing_not_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = _full_files()
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files, execute_error=True),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"]
    assert any("无法扫描工作区的正式产物" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_glob_counting_excludes_language_sidecars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two real cluster notes plus a sidecar must not satisfy a ≥3 glob: the
    sidecar matches ``cluster-*.md`` but never counts."""
    params = {"topic": "AI capex", "slug": "ai-capex", "workspace_dir": ".", "as_of": "2026-10-23"}
    base = "research/2026-10-23-topic-ai-capex"
    files = {
        f"{base}/cluster-gpu.md": "GPU " * 100,
        f"{base}/cluster-power.md": "电力 " * 100,
        # The sidecar that used to pad the count.
        f"{base}/cluster-gpu.md.language.md": "# 语言审查清单\n" + "条目" * 30,
    }
    result = await run_check_done(
        workflow="topic-research",
        params=params,
        backend=_make_backend(files),
        workspace_id=WS,
    )
    assert not result["done"]
    assert any(
        "cluster-*.md" in m and "需要 ≥3 个匹配，实际 2" in m for m in result["missing"]
    )


# ------------------------------------------ round-5: declared paths, window, scan


@pytest.mark.asyncio
async def test_published_archive_needs_no_language_record_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An earlier same-day archive (banner-prefixed, different hash, no
    sidecar) must not block an unrelated manual close either."""
    files = _preview_files()
    files["published/2026-10-23-older-call-AAPL.md"] = "# Dalton 正式发布\n……\n" + "旧归档" * 80
    _patch_knowledge(monkeypatch, ["drivers", "debate"])
    _patch_verdicts(monkeypatch, [_verdict_row("NO_CHANGE", trigger_kind="earnings")])

    result = await run_check_done(
        workflow="dalton-earnings-preview",
        params=PREVIEW_PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert result["done"], result["missing"]


@pytest.mark.asyncio
async def test_contract_declared_note_is_checked_regardless_of_mtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """industry.md is a declared artifact: outside the run's window it still
    owes its two rounds — and a reused note with same-hash records passes
    without any re-review."""
    files = _full_files()
    files.pop("research/2026-10-23-ic/industry.md.language.json", None)
    ancient = 1_600_000_000  # well before the journal's recorded_at stamps
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    missing_sidecar = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files, mtimes={"research/2026-10-23-ic/industry.md": ancient}),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not missing_sidecar["done"]
    assert any(
        "industry.md.language.json" in m and "缺少语言审查记录" in m
        for m in missing_sidecar["missing"]
    )

    # The reused note: old mtime, records bound to its current hash -> pass.
    files["research/2026-10-23-ic/industry.md.language.json"] = _language_json(
        files["research/2026-10-23-ic/industry.md"]
    )
    reused = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files, mtimes={"research/2026-10-23-ic/industry.md": ancient}),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert reused["done"], reused["missing"]


@pytest.mark.asyncio
async def test_manual_stale_round2_with_no_run_asks_for_round2_not_run_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Manual close (no same-name run), declared draft's round-2 hash stale:
    the message names the fix (another round 2), not a run hunt."""
    files = _preview_files()
    files[f"{PREVIEW_DRAFT}.language.json"] = _language_json(
        files[PREVIEW_DRAFT], round2_sha=_draft_hash("被改过的旧终稿")
    )
    _patch_knowledge(monkeypatch, ["drivers", "debate"])
    _patch_verdicts(monkeypatch, [_verdict_row("NO_CHANGE", trigger_kind="earnings")])

    result = await run_check_done(
        workflow="dalton-earnings-preview",
        params=PREVIEW_PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"]
    gap = next(m for m in result["missing"] if "language.json" in m)
    assert "在第 2 轮语言审查后被改过" in gap and "check_language(round=2)" in gap
    assert "找不到" not in gap and "无法核对" not in gap


@pytest.mark.asyncio
async def test_scan_rc_nonzero_is_missing_and_missing_roots_are_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = _full_files()
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    # find exits nonzero (unreadable directory): the listing is untrustworthy.
    unreadable = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files, scan_rc=1),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not unreadable["done"]
    assert any("无法扫描工作区的正式产物" in m for m in unreadable["missing"])


@pytest.mark.asyncio
async def test_scan_without_any_root_directories_is_empty_not_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No drafts/ and no research/ at all: the scan is empty, not failed."""
    backend = _make_backend({"model/META-model-v01.xlsx": "x" * 1200})
    assert await check_done_tools._scan_reviewable_since(backend, 0) == []


@pytest.mark.asyncio
async def test_manual_window_falls_back_to_last_24h_for_latest_as_of(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """as_of=latest and no thread start readable (no DB in unit tests): the
    window is the past 24 hours — a note from an hour ago counts, one from 25
    hours ago does not."""
    params = {"ticker": "META", "quarter": "FY26Q3", "as_of": "latest"}
    draft = "drafts/latest-preview-FY26Q3.md"
    files = {
        draft: "# 前瞻\n" + "判断" * 300,
        f"{draft}.audit.md": _sidecar_for("# 前瞻\n" + "判断" * 300),
        f"{draft}.language.json": _language_json("# 前瞻\n" + "判断" * 300),
        "research/latest-preview-FY26Q3/predictions.json": json.dumps(
            {"predictions": [{"id": "P1", "metric": "revenue"}] * 3}
        ),
        "research/notes/fresh.md": "一小时前的笔记" * 50,
        "research/notes/old.md": "25 小时前的笔记" * 50,
    }
    _patch_knowledge(monkeypatch, ["drivers", "debate"], thread_start_epoch=None)
    _patch_verdicts(monkeypatch, [_verdict_row("NO_CHANGE", trigger_kind="earnings")])

    now = int(time.time())
    result = await run_check_done(
        workflow="dalton-earnings-preview",
        params=params,
        backend=_make_backend(
            files,
            mtimes={
                "research/notes/fresh.md": now - 3600,
                "research/notes/old.md": now - 25 * 3600,
            },
        ),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"]
    assert any("fresh.md.language.json" in m for m in result["missing"])
    assert not any("old.md" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_language_review_disjunct_ignores_neighbour_unfinished_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 2 recorded the review-pass hash and the draft changed after it:
    the language check reconciles against the same-name run's journal
    directly. A neighbouring (other-workflow, unfinished) run must not turn
    that lookup into 无法核对 — that neighbour may still cost the REVIEW
    check its own missing entry, which is that check's rule."""
    files = _full_files()
    # An unfinished run of ANOTHER workflow on the same thread.
    files[".agents/threads/short-1/workflows/task-crashed/workflow.js"] = "// full-coverage"
    # The draft changed after the review pass: current != review sha.
    review_sha = _draft_hash(files[DRAFT])
    files[DRAFT] = files[DRAFT] + "\n事后改动。\n"
    doc = json.loads(files[f"{DRAFT}.language.json"])
    doc["rounds"][1]["draft_sha256"] = review_sha
    files[f"{DRAFT}.language.json"] = json.dumps(doc, ensure_ascii=False)
    _patch_knowledge(monkeypatch, IC_DOCS)
    _patch_verdicts(monkeypatch, [_verdict_row("NEW_THESIS")])

    result = await run_check_done(
        workflow="initial-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not result["done"]
    # The review check's own unfinished-run refusal stands (its rule, not
    # the language check's); the language check itself adds no gap.
    assert any("未结束的 workflow run" in m for m in result["missing"])
    assert not any("语言审查" in m or "language.json" in m for m in result["missing"])


# --- Wake-before-Eastern-midnight: the window binds to the turn's start ----


def _wake_delta_files(*, material: str = "yes", note: str = "research/2026-10-26-delta.md") -> dict[str, str]:
    """A healthy manual dalton-thesis-delta workspace: commit state on disk,
    one verdict row, and the delta note named for the EASTERN business day
    (2026-10-26 ET) while the agent's params will say 2026-10-27."""
    note_text = "# 增量\n" + "变化" * 200
    return {
        "research/tracker/last_run.json": json.dumps(
            {"ticker": "META", "run_id": "20261027-0310", "material": material, "until": "2026-10-26"}
        ),
        "research/tracker/updates.log": "2026-10-27 03:40 | 20261027-0310 | material=yes | 摘要\n",
        note: note_text,
    }


# UTC 2026-10-27T03:10Z == 2026-10-26 23:10 Eastern: the wake fires the
# evening BEFORE the Eastern business day the agent's as_of will name.
_WAKE_EPOCH = int(datetime(2026, 10, 27, 3, 10, tzinfo=timezone.utc).timestamp())


@pytest.mark.asyncio
async def test_wake_before_eastern_midnight_binds_window_to_turn_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Manual path, woken 2026-10-26 23:10 ET, agent passes as_of=2026-10-27
    and names the note for the Eastern day (2026-10-26): the window starts at
    the turn's start, so the verdict/note written during the turn count and
    the contract reports done."""
    captured = _patch_knowledge_capture(monkeypatch, ["thesis"])
    _patch_verdicts(monkeypatch, [_verdict_row(
            "THESIS_STRENGTHENED",
            "internal_material",
            payoff={"changed": False, "reason": "none"},
        )])
    # This turn's start: the wake time, read from conversation_responses.
    monkeypatch.setattr(
        check_done_tools,
        "_run_start_epoch",
        create_autospec(
            check_done_tools._run_start_epoch,
            return_value=_WAKE_EPOCH,
        ),
    )

    result = await run_check_done(
        workflow="dalton-thesis-delta",
        params={"ticker": "META", "as_of": "2026-10-27"},
        backend=_make_backend(
            _wake_delta_files(), mtimes={"research/2026-10-26-delta.md": _WAKE_EPOCH + 1800}
        ),
        workspace_id=WS,
        thread_id="short-1",
        conversation_run_id="resp-wake",
    )
    assert result["done"], result["missing"]

    # The knowledge-version window is the TURN's start (03:10Z), not the
    # as_of day's Eastern midnight (2026-10-27T04:00Z), which would sit after
    # everything the turn wrote.
    assert captured["args"][2] == datetime.fromtimestamp(_WAKE_EPOCH, tz=timezone.utc)


@pytest.mark.asyncio
async def test_delta_note_variant_accepts_the_eastern_day_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """as_of=2026-10-27 renders research/2026-10-27-delta.md, which does not
    exist; the contract accepts the note the run actually wrote
    (research/2026-10-26-delta.md) because its mtime is inside the run's
    window."""
    _patch_knowledge(
        monkeypatch, ["thesis"], start_epochs={"resp-wake": _WAKE_EPOCH}
    )
    _patch_verdicts(monkeypatch, [_verdict_row(
            "THESIS_STRENGTHENED",
            "internal_material",
            payoff={"changed": False, "reason": "none"},
        )])

    result = await run_check_done(
        workflow="dalton-thesis-delta",
        params={"ticker": "META", "as_of": "2026-10-27"},
        backend=_make_backend(
            _wake_delta_files(), mtimes={"research/2026-10-26-delta.md": _WAKE_EPOCH + 1800}
        ),
        workspace_id=WS,
        thread_id="short-1",
        conversation_run_id="resp-wake",
    )
    assert result["done"], result["missing"]
    assert not any("不存在" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_delta_note_variant_outside_window_is_still_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A same-glob note whose mtime predates the run's window does not stand
    in for this run's deliverable: the missing entry names both the expected
    path and the variant glob."""
    _patch_knowledge(
        monkeypatch, ["thesis"], start_epochs={"resp-wake": _WAKE_EPOCH}
    )
    _patch_verdicts(monkeypatch, [_verdict_row("THESIS_STRENGTHENED", "internal_material")])

    result = await run_check_done(
        workflow="dalton-thesis-delta",
        params={"ticker": "META", "as_of": "2026-10-27"},
        backend=_make_backend(
            _wake_delta_files(), mtimes={"research/2026-10-26-delta.md": _WAKE_EPOCH - 86400}
        ),
        workspace_id=WS,
        thread_id="short-1",
        conversation_run_id="resp-wake",
    )
    assert not result["done"]
    assert any(
        "research/2026-10-27-delta.md" in m and "research/*-delta.md" in m
        for m in result["missing"]
    )


@pytest.mark.asyncio
async def test_explicit_delta_note_param_wins_over_dated_template(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """params["delta_note"] (the path the agent says it wrote) replaces the
    dated template, no variant search needed, as long as its mtime is within
    the current run's window."""
    _patch_knowledge(
        monkeypatch, ["thesis"], start_epochs={"resp-wake": _WAKE_EPOCH}
    )
    _patch_verdicts(monkeypatch, [_verdict_row(
            "THESIS_STRENGTHENED",
            "internal_material",
            payoff={"changed": False, "reason": "none"},
        )])

    result = await run_check_done(
        workflow="dalton-thesis-delta",
        params={
            "ticker": "META",
            "as_of": "2026-10-27",
            "delta_note": "research/2026-10-26-delta.md",
        },
        backend=_make_backend(
            _wake_delta_files(), mtimes={"research/2026-10-26-delta.md": _WAKE_EPOCH + 1800}
        ),
        workspace_id=WS,
        thread_id="short-1",
        conversation_run_id="resp-wake",
    )
    assert result["done"], result["missing"]


@pytest.mark.asyncio
async def test_explicit_delta_note_param_stale_mtime_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicitly passed path_param (delta_note) whose mtime predates this
    run's window must fail freshness check and explain the reason."""
    _patch_knowledge(
        monkeypatch, ["thesis"], start_epochs={"resp-wake": _WAKE_EPOCH}
    )
    _patch_verdicts(monkeypatch, [_verdict_row("THESIS_STRENGTHENED", "internal_material")])

    result = await run_check_done(
        workflow="dalton-thesis-delta",
        params={
            "ticker": "META",
            "as_of": "2026-10-27",
            "delta_note": "research/2026-10-20-delta.md",
        },
        backend=_make_backend(
            _wake_delta_files(note="research/2026-10-20-delta.md"),
            mtimes={"research/2026-10-20-delta.md": _WAKE_EPOCH - 3600},
        ),
        workspace_id=WS,
        thread_id="short-1",
        conversation_run_id="resp-wake",
    )
    assert result["done"] is False
    assert any(
        "research/2026-10-20-delta.md" in m
        and "不是本轮写的" in m
        and "期望路径" in m
        for m in result["missing"]
    )


@pytest.mark.asyncio
async def test_variant_glob_rejects_old_or_undated_filename_even_when_mtime_in_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A re-saved old file (or an undated file) matching variant_glob whose
    mtime falls inside this run's window must NOT be accepted when its
    filename date is neither as_of nor the window start's Eastern business day."""
    _patch_knowledge(
        monkeypatch, ["thesis"], start_epochs={"resp-wake": _WAKE_EPOCH}
    )
    _patch_verdicts(monkeypatch, [_verdict_row("THESIS_STRENGTHENED", "internal_material")])

    for bad_note in ("research/2026-10-20-delta.md", "research/undated-delta.md"):
        result = await run_check_done(
            workflow="dalton-thesis-delta",
            params={"ticker": "META", "as_of": "2026-10-27"},
            backend=_make_backend(
                _wake_delta_files(note=bad_note),
                mtimes={bad_note: _WAKE_EPOCH + 1800},
            ),
            workspace_id=WS,
            thread_id="short-1",
            conversation_run_id="resp-wake",
        )
        assert result["done"] is False
        assert any(
            "research/2026-10-27-delta.md" in m and "research/*-delta.md" in m
            for m in result["missing"]
        )


@pytest.mark.asyncio
async def test_resolved_variant_draft_flows_to_closing_sidecar_and_language_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When dalton-earnings-preview accepts drafts/2026-10-26-preview-FY26Q3.md
    via variant_glob while as_of=2026-10-27, closing's check_draft and
    language_review must inspect the resolved 2026-10-26 draft and its sidecars
    rather than demanding nonexistent 2026-10-27 sidecars."""
    _patch_knowledge(
        monkeypatch, ["drivers", "debate"], start_epochs={"resp-wake": _WAKE_EPOCH}
    )
    _patch_verdicts(monkeypatch, [_verdict_row("NO_CHANGE", trigger_kind="earnings")])

    draft_26 = "drafts/2026-10-26-preview-FY26Q3.md"
    draft_text = "# 前瞻\n" + "判断" * 300
    push_27 = "research/push/2026-10-27-earnings-preview-FY26Q3.md"
    push_text = "## 结论\n维持。\n"
    pred_27 = "research/2026-10-27-preview-FY26Q3/predictions.json"
    files = {
        draft_26: draft_text,
        "drafts/2026-10-26-preview-FY26Q3.audit.md": _sidecar_for(draft_text),
        f"{draft_26}.language.json": _language_json(draft_text),
        push_27: push_text,
        f"{push_27}.language.json": _language_json(push_text),
        pred_27: json.dumps({"predictions": [{"id": "P1", "metric": "revenue"}] * 3}),
    }
    mtimes = {
        draft_26: _WAKE_EPOCH + 600,
        push_27: _WAKE_EPOCH + 600,
    }
    result = await run_check_done(
        workflow="dalton-earnings-preview",
        params={"ticker": "META", "quarter": "FY26Q3", "as_of": "2026-10-27"},
        backend=_make_backend(files, mtimes=mtimes),
        workspace_id=WS,
        thread_id="short-1",
        conversation_run_id="resp-wake",
    )
    assert result["done"] is True, result["missing"]


@pytest.mark.asyncio
async def test_verdict_from_sibling_thread_in_same_workspace_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A verdict written in the same workspace and time window by another
    thread must not satisfy this thread's check; only this thread's own verdict
    passes."""
    _patch_knowledge(
        monkeypatch, ["thesis"], start_epochs={"resp-wake": _WAKE_EPOCH}
    )
    _patch_verdicts(
        monkeypatch,
        [
            _verdict_row(
                "THESIS_STRENGTHENED",
                "earnings",
                conversation_thread_id="other-thread-99",
            )
        ],
    )
    rejected = await run_check_done(
        workflow="dalton-thesis-delta",
        params={"ticker": "META", "as_of": "2026-10-27"},
        backend=_make_backend(
            _wake_delta_files(), mtimes={"research/2026-10-26-delta.md": _WAKE_EPOCH + 1800}
        ),
        workspace_id=WS,
        thread_id="short-1",
        conversation_run_id="resp-wake",
    )
    assert rejected["done"] is False
    assert any("没有符合条件的 verdict" in m for m in rejected["missing"])

    _patch_verdicts(
        monkeypatch,
        [
            _verdict_row(
                "THESIS_STRENGTHENED",
                "internal_material",
                conversation_thread_id="short-1",
                payoff={"changed": False, "reason": "none"},
            )
        ],
    )
    accepted = await run_check_done(
        workflow="dalton-thesis-delta",
        params={"ticker": "META", "as_of": "2026-10-27"},
        backend=_make_backend(
            _wake_delta_files(), mtimes={"research/2026-10-26-delta.md": _WAKE_EPOCH + 1800}
        ),
        workspace_id=WS,
        thread_id="short-1",
        conversation_run_id="resp-wake",
    )
    assert accepted["done"] is True, accepted["missing"]


# --- Same-as_of reruns: every contract artifact must be THIS run's writing ---


# A second delta run later the same as_of day: its window starts here.
_SECOND_RUN_EPOCH = int(datetime(2026, 10, 27, 13, 0, tzinfo=timezone.utc).timestamp())


def _second_run_files() -> dict[str, str]:
    """A healthy thesis-delta workspace whose note keeps the template's own
    dated spelling (no variant needed): as_of names the same day as the run."""
    return {
        "research/tracker/last_run.json": json.dumps(
            {"ticker": "META", "run_id": "20261027-1300", "material": "yes", "until": "2026-10-27"}
        ),
        "research/tracker/updates.log": "2026-10-27 13:05 | 20261027-1300 | material=yes | s\n",
        "research/2026-10-27-delta.md": "# 增量\n" + "变化" * 200,
    }


def _patch_second_run_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        check_done_tools,
        "_run_start_epoch",
        create_autospec(
            check_done_tools._run_start_epoch,
            return_value=_SECOND_RUN_EPOCH,
        ),
    )


@pytest.mark.asyncio
async def test_same_as_of_rerun_rejects_the_morning_runs_template_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Second run of the same as_of day: the note left by the morning run
    (template path, exists, big enough) is NOT this run's writing — judged
    missing with the expected path."""
    _patch_second_run_start(monkeypatch)
    _patch_knowledge(monkeypatch, ["thesis"])
    _patch_verdicts(monkeypatch, [_verdict_row("THESIS_STRENGTHENED", "internal_material")])

    result = await run_check_done(
        workflow="dalton-thesis-delta",
        params={"ticker": "META", "as_of": "2026-10-27"},
        backend=_make_backend(
            _second_run_files(),
            mtimes={
                "research/2026-10-27-delta.md": _SECOND_RUN_EPOCH - 3600,
                "research/tracker/last_run.json": _SECOND_RUN_EPOCH + 60,
                "research/tracker/updates.log": _SECOND_RUN_EPOCH + 60,
            },
        ),
        workspace_id=WS,
        thread_id="short-1",
        conversation_run_id="resp-2nd",
    )
    assert result["done"] is False
    assert any(
        "不是本轮写的" in m
        and "research/2026-10-27-delta.md" in m
        and "期望路径" in m
        for m in result["missing"]
    )


@pytest.mark.asyncio
async def test_same_as_of_rerun_passes_when_this_run_rewrites_the_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rewritten inside this run's window (even 2s behind the window start —
    sandbox clock skew): the contract completes."""
    _patch_second_run_start(monkeypatch)
    _patch_knowledge(monkeypatch, ["thesis"])
    _patch_verdicts(monkeypatch, [_verdict_row(
            "THESIS_STRENGTHENED",
            "internal_material",
            payoff={"changed": False, "reason": "none"},
        )])

    result = await run_check_done(
        workflow="dalton-thesis-delta",
        params={"ticker": "META", "as_of": "2026-10-27"},
        backend=_make_backend(
            _second_run_files(),
            mtimes={
                # 2s behind the run start: inside the shared 5s tolerance.
                "research/2026-10-27-delta.md": _SECOND_RUN_EPOCH - 2,
                "research/tracker/last_run.json": _SECOND_RUN_EPOCH + 60,
                "research/tracker/updates.log": _SECOND_RUN_EPOCH + 60,
            },
        ),
        workspace_id=WS,
        thread_id="short-1",
        conversation_run_id="resp-2nd",
    )
    assert result["done"], result["missing"]


@pytest.mark.asyncio
async def test_same_as_of_rerun_rejects_a_stale_last_run_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """last_run.json is a contract artifact like the rest: a commit record
    from the morning run does not close the afternoon run."""
    _patch_second_run_start(monkeypatch)
    _patch_knowledge(monkeypatch, ["thesis"])
    _patch_verdicts(monkeypatch, [_verdict_row("THESIS_STRENGTHENED", "internal_material")])

    result = await run_check_done(
        workflow="dalton-thesis-delta",
        params={"ticker": "META", "as_of": "2026-10-27"},
        backend=_make_backend(
            _second_run_files(),
            mtimes={
                "research/2026-10-27-delta.md": _SECOND_RUN_EPOCH + 60,
                "research/tracker/last_run.json": _SECOND_RUN_EPOCH - 3600,
                "research/tracker/updates.log": _SECOND_RUN_EPOCH + 60,
            },
        ),
        workspace_id=WS,
        thread_id="short-1",
        conversation_run_id="resp-2nd",
    )
    assert result["done"] is False
    assert any(
        "不是本轮写的" in m and "research/tracker/last_run.json" in m
        for m in result["missing"]
    )


@pytest.mark.asyncio
async def test_named_run_without_readable_start_reports_retryable_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """conversation_run_id provided but its start cannot be read: the check
    reports the dedicated gap instead of silently widening the window; with
    no run id at all, the legacy fallback windows still apply."""
    # No start epoch for "resp-undated": the DB stub answers None for it.
    _patch_knowledge(monkeypatch, ["thesis"], start_epochs={"short-1": _SECOND_RUN_EPOCH})
    _patch_verdicts(monkeypatch, [_verdict_row("THESIS_STRENGTHENED", "internal_material")])

    result = await run_check_done(
        workflow="dalton-thesis-delta",
        params={"ticker": "META", "as_of": "2026-10-27"},
        backend=_make_backend(
            _second_run_files(),
            mtimes={
                "research/2026-10-27-delta.md": _SECOND_RUN_EPOCH - 3600,
                "research/tracker/last_run.json": _SECOND_RUN_EPOCH + 60,
                "research/tracker/updates.log": _SECOND_RUN_EPOCH + 60,
            },
        ),
        workspace_id=WS,
        thread_id="short-1",
        conversation_run_id="resp-undated",
    )
    assert result["done"] is False
    assert any(
        "无法核对本轮完成情况" in m and "读不到本轮开始时间" in m and "dalton_check_done" in m
        for m in result["missing"]
    )

    # Without a run id, the same workspace falls back to the thread-start
    # window (the morning note is in-window there, so no such gap appears).
    no_id = await run_check_done(
        workflow="dalton-thesis-delta",
        params={"ticker": "META", "as_of": "2026-10-27"},
        backend=_make_backend(
            _second_run_files(),
            mtimes={
                "research/2026-10-27-delta.md": _SECOND_RUN_EPOCH - 3600,
                "research/tracker/last_run.json": _SECOND_RUN_EPOCH + 60,
                "research/tracker/updates.log": _SECOND_RUN_EPOCH + 60,
            },
        ),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert not any("无法核对本轮完成情况" in m for m in no_id["missing"])


# --- fresh_this_run: the run-window gate is opt-in per contract artifact ----


@pytest.mark.asyncio
async def test_publish_reuses_last_rounds_approved_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """dalton-publish on the draft awaiting_pm'd LAST round (unchanged, hash
    and approval still valid): the draft is not fresh_this_run, so its old
    mtime is no gap — the contract completes on content, not on which round
    last touched the file."""
    from src.dalton.publish.files import prepend_publication_banner

    _patch_pending(monkeypatch, error=RuntimeError("must not be queried"))
    # This round's run is named and dated (started now); the draft is a day
    # old — that gap is exactly what must NOT matter for a non-fresh artifact.
    monkeypatch.setattr(
        check_done_tools,
        "_run_start_epoch",
        create_autospec(
            check_done_tools._run_start_epoch,
            return_value=int(datetime.now(timezone.utc).timestamp()),
        ),
    )
    files = _publish_files()
    files["published/2026-10-23-call-META.md"] = prepend_publication_banner(
        files[PUB_DRAFT],
        title="Conviction Call",
        kind="conviction_call",
        published_date="2026-10-23",
        approver_user_id="user-1",
        approved_at="2026-10-23T00:00:00Z",
        reviewer_model="gpt-6.1-sol-oauth",
        reviewer_family="openai",
        publication_id="pr-1",
    )
    stale = int((datetime.now(timezone.utc) - timedelta(days=1)).timestamp())
    result = await run_check_done(
        workflow="dalton-publish",
        params=PUB_PARAMS,
        backend=_make_backend(files, mtimes={PUB_DRAFT: stale}),
        workspace_id=WS,
        user_id="user-1",
        thread_id="short-1",
        conversation_run_id="resp-publish",
    )
    assert result["done"], result["missing"]


@pytest.mark.asyncio
async def test_wake_skill_old_note_is_still_missing_under_fresh_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fresh gate stays on the wake skills' own deliverables: thesis-delta's
    note from an earlier run does not close this run (contract marks it
    fresh_this_run)."""
    _patch_second_run_start(monkeypatch)
    _patch_knowledge(monkeypatch, ["thesis"])
    _patch_verdicts(monkeypatch, [_verdict_row("THESIS_STRENGTHENED", "internal_material")])

    result = await run_check_done(
        workflow="dalton-thesis-delta",
        params={"ticker": "META", "as_of": "2026-10-27"},
        backend=_make_backend(
            _second_run_files(),
            mtimes={
                "research/2026-10-27-delta.md": _SECOND_RUN_EPOCH - 3600,
                "research/tracker/last_run.json": _SECOND_RUN_EPOCH + 60,
                "research/tracker/updates.log": _SECOND_RUN_EPOCH + 60,
            },
        ),
        workspace_id=WS,
        thread_id="short-1",
        conversation_run_id="resp-2nd",
    )
    assert result["done"] is False
    assert any("不是本轮写的" in m and "research/2026-10-27-delta.md" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_today_anchor_is_the_window_start_across_utc_midnight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run starts 23:50 UTC, last_run.json committed 23:59, the check runs
    after the UTC midnight crossing: "today" anchors to the run's window
    start (not max with UTC midnight), so the commit passes."""
    day_d = datetime(2026, 10, 27, 23, 50, tzinfo=timezone.utc)
    _freeze_execution_day(monkeypatch, "2026-10-28")  # the check runs the NEXT day
    monkeypatch.setattr(
        check_done_tools,
        "_run_start_epoch",
        create_autospec(check_done_tools._run_start_epoch, return_value=int(day_d.timestamp())),
    )
    _patch_knowledge(monkeypatch, ["thesis"])
    _patch_verdicts(monkeypatch, [_verdict_row(
            "THESIS_STRENGTHENED",
            "internal_material",
            payoff={"changed": False, "reason": "none"},
        )])

    files = _second_run_files()
    # The note names the run's as_of day (10-27), written this run.
    note = "research/2026-10-27-delta.md"
    result = await run_check_done(
        workflow="dalton-thesis-delta",
        params={"ticker": "META", "as_of": "2026-10-27"},
        backend=_make_backend(
            files,
            mtimes={
                note: int(datetime(2026, 10, 27, 23, 55, tzinfo=timezone.utc).timestamp()),
                "research/tracker/last_run.json": int(datetime(2026, 10, 27, 23, 59, tzinfo=timezone.utc).timestamp()),
                "research/tracker/updates.log": int(datetime(2026, 10, 27, 23, 59, tzinfo=timezone.utc).timestamp()),
            },
        ),
        workspace_id=WS,
        thread_id="short-1",
        conversation_run_id="resp-night",
    )
    assert result["done"], result["missing"]


@pytest.mark.asyncio
async def test_stale_template_falls_through_to_a_qualifying_variant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The as_of-spelled note exists but is last round's; this run wrote the
    Eastern-day spelling: the variant search runs for the STALE template file
    too, and the qualifying variant completes the contract."""
    _patch_knowledge(
        monkeypatch, ["thesis"], start_epochs={"resp-wake": _WAKE_EPOCH}
    )
    _patch_verdicts(monkeypatch, [_verdict_row(
            "THESIS_STRENGTHENED",
            "internal_material",
            payoff={"changed": False, "reason": "none"},
        )])

    old_note = "# 旧\n" + "变化" * 200
    new_note = "# 新\n" + "变化" * 200
    files = {
        **_wake_delta_files(),
        "research/2026-10-27-delta.md": old_note,  # as_of spelling, STALE
        "research/2026-10-26-delta.md": new_note,  # Eastern-day spelling, this run
    }
    result = await run_check_done(
        workflow="dalton-thesis-delta",
        params={"ticker": "META", "as_of": "2026-10-27"},
        backend=_make_backend(
            files,
            mtimes={
                "research/2026-10-27-delta.md": _WAKE_EPOCH - 86400,
                # 2s before the window start: inside the shared tolerance.
                "research/2026-10-26-delta.md": _WAKE_EPOCH - 2,
            },
        ),
        workspace_id=WS,
        thread_id="short-1",
        conversation_run_id="resp-wake",
    )
    assert result["done"], result["missing"]
    # Not a pass on the stale template: no freshness gap was reported at all.
    assert not any("不是本轮写的" in m for m in result["missing"])


# --- dalton-earnings-calendar: mirror + wake-signal closing checks (calendar-publish) ---


@pytest.mark.asyncio
async def test_earnings_calendar_check_done_mirror_missing_is_not_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 10-31 incident shape: the ledger exists, the run claims a refresh,
    but no mirror row was ever published — done must be False."""
    _patch_knowledge(monkeypatch, [])
    _patch_calendar_signal(monkeypatch, status=None)
    _patch_home_workspace(monkeypatch)
    _patch_calendar_mirror(monkeypatch, None)
    result = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=CAL_PARAMS,
        backend=_make_backend(_cal_files()),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
    )
    assert result["done"] is False
    assert any(
        "台账镜像未发布或与当前台账不一致" in m and "dalton_publish_earnings_calendar" in m
        for m in result["missing"]
    ), result["missing"]


@pytest.mark.asyncio
async def test_earnings_calendar_check_done_mirror_stale_publish_is_not_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mirror published BEFORE this round's window is yesterday's mirror:
    this round owes a fresh publish."""
    _patch_knowledge(monkeypatch, [])
    _patch_calendar_signal(monkeypatch, status=None)
    _patch_home_workspace(monkeypatch)
    _patch_calendar_mirror(
        monkeypatch,
        _cal_ledger(),
        published_at=datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc),
    )
    result = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=CAL_PARAMS,
        backend=_make_backend(_cal_files()),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
    )
    assert result["done"] is False
    assert any(
        "发布时间不在本轮窗口内" in m and "dalton_publish_earnings_calendar" in m
        for m in result["missing"]
    ), result["missing"]


@pytest.mark.asyncio
async def test_earnings_calendar_check_done_mirror_content_mismatch_is_not_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mirror carrying different content than the ledger on disk (the file
    was edited after publishing) fails even though published_at is fresh —
    and the canonical hash, not jsonb key order, decides the comparison."""
    _patch_knowledge(monkeypatch, [])
    _patch_calendar_signal(monkeypatch, status=None)
    _patch_home_workspace(monkeypatch)
    stale_ledger = _cal_ledger()
    stale_ledger["entries"]["META"]["date"] = "2026-10-29"
    _patch_calendar_mirror(monkeypatch, stale_ledger)
    result = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=CAL_PARAMS,
        backend=_make_backend(_cal_files()),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
    )
    assert result["done"] is False
    assert any(
        "镜像内容与当前台账文件不同" in m and "dalton_publish_earnings_calendar" in m
        for m in result["missing"]
    ), result["missing"]


@pytest.mark.asyncio
async def test_earnings_calendar_check_done_mirror_matches_is_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mirror published this round with the current ledger's canonical hash —
    and a reshuffled stored key order (jsonb round-trip) still matches."""
    _patch_knowledge(monkeypatch, [])
    _patch_calendar_all_good(monkeypatch)
    result = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=CAL_PARAMS,
        backend=_make_backend(_cal_files()),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
    )
    assert result["done"] is True, result["missing"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ledger_text", "expected_gap"),
    [
        (None, "读不到"),
        ("{not json", "不是合法 JSON"),
        ('{"updated": "2026-10-23"}', "校验不通过"),
    ],
)
async def test_earnings_calendar_check_done_unreadable_ledger_is_not_done(
    monkeypatch: pytest.MonkeyPatch,
    ledger_text: str | None,
    expected_gap: str,
) -> None:
    """A ledger the check cannot read/parse/validate names the cause and the
    fix (publish), never a pass."""
    _patch_knowledge(monkeypatch, [])
    _patch_calendar_signal(monkeypatch, status=None)
    _patch_home_workspace(monkeypatch)
    _patch_calendar_mirror(monkeypatch, _cal_ledger())
    files = _cal_files()
    if ledger_text is None:
        del files[CAL_LEDGER_PATH]
    else:
        files[CAL_LEDGER_PATH] = ledger_text
    result = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=CAL_PARAMS,
        backend=_make_backend(files),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
    )
    assert result["done"] is False
    assert any(
        expected_gap in m and CAL_LEDGER_PATH in m and "dalton_publish_earnings_calendar" in m
        for m in result["missing"]
    ), result["missing"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "woken"])
async def test_earnings_calendar_check_done_open_wake_signal_is_not_done(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    """The second half of the 10-31 incident: the mirror is fine but this
    week's calendar wake signal is still open (pending leftover or woken by
    the automation) — not done until the agent closes it."""
    _patch_knowledge(monkeypatch, [])
    _patch_home_workspace(monkeypatch)
    _patch_calendar_mirror(monkeypatch, _cal_ledger())
    _patch_calendar_signal(monkeypatch, status=status)
    result = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=CAL_PARAMS,
        backend=_make_backend(_cal_files()),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
    )
    assert result["done"] is False
    assert any(
        "尚未关闭" in m and "weekly:" in m and "dalton_resolve_signals" in m
        for m in result["missing"]
    ), result["missing"]


@pytest.mark.asyncio
async def test_earnings_calendar_check_done_expired_signal_is_not_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An expired signal is a PAST round's leftover, not this round's debt —
    and only the CURRENT week is queried, so a lingering expired row from an
    earlier week cannot block a manual refresh that crossed the week boundary."""
    from zoneinfo import ZoneInfo

    from src.dalton.settings import get_dalton_settings

    _patch_knowledge(monkeypatch, [])
    _patch_home_workspace(monkeypatch)
    _patch_calendar_mirror(monkeypatch, _cal_ledger())
    fetched = _patch_calendar_signal(monkeypatch, status="expired")
    result = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=CAL_PARAMS,
        backend=_make_backend(_cal_files()),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
    )
    assert result["done"] is True, result["missing"]
    # Exactly one week key — the check-time week in the automation timezone —
    # is ever queried; historical weeks are not.
    assert fetched.call_count == 1
    queried_key = fetched.call_args[0][2]
    tz = ZoneInfo(get_dalton_settings().timezone)
    local_now = datetime.now(timezone.utc).astimezone(tz).date()
    iso_year, iso_week, _ = local_now.isocalendar()
    assert queried_key == f"weekly:{iso_year}-W{iso_week:02d}"


@pytest.mark.asyncio
async def test_earnings_calendar_check_done_resolved_wake_signal_is_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A manual refresh that (per the SKILL) closes the week's leftover
    pending signal passes: resolved reads as closed."""
    _patch_knowledge(monkeypatch, [])
    _patch_home_workspace(monkeypatch)
    _patch_calendar_mirror(monkeypatch, _cal_ledger())
    _patch_calendar_signal(monkeypatch, status="resolved")
    result = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=CAL_PARAMS,
        backend=_make_backend(_cal_files()),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
    )
    assert result["done"] is True, result["missing"]


@pytest.mark.asyncio
async def test_earnings_calendar_check_done_manual_run_without_signal_skips_signal_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No weekly:<ISO week> signal row exists (PM manual trigger before the
    weekly cron): the signal check stays silent, only the mirror matters."""
    _patch_knowledge(monkeypatch, [])
    _patch_home_workspace(monkeypatch)
    _patch_calendar_all_good(monkeypatch)
    result = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=CAL_PARAMS,
        backend=_make_backend(_cal_files()),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
    )
    assert result["done"] is True, result["missing"]
    assert not any("唤醒信号" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_earnings_calendar_check_done_signal_and_mirror_query_failures_are_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail-closed: a dead mirror or signal query is 无法核对, never a pass."""
    _patch_knowledge(monkeypatch, [])
    _patch_home_workspace(monkeypatch)
    _patch_calendar_mirror(
        monkeypatch, None, error=RuntimeError("pool exhausted")
    )
    _patch_calendar_signal(monkeypatch, error=RuntimeError("pool exhausted"))
    result = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=CAL_PARAMS,
        backend=_make_backend(_cal_files()),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
    )
    assert result["done"] is False
    assert any("财报日历镜像无法核对" in m for m in result["missing"])
    assert any("财报日历唤醒信号无法核对" in m for m in result["missing"])


@pytest.mark.asyncio
async def test_earnings_calendar_check_done_without_user_id_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mirror and the signal both live under the calling user; without
    user_id neither can be verified, so both report their missing entry."""
    _patch_knowledge(monkeypatch, [])
    result = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=CAL_PARAMS,
        backend=_make_backend(_cal_files()),
        workspace_id=None,
        user_id=None,
        thread_id="short-1",
    )
    assert result["done"] is False
    assert any("缺少 user_id，财报日历镜像无法核对" in m for m in result["missing"])
    assert any("缺少 user_id，财报日历唤醒信号无法核对" in m for m in result["missing"])



# ------------------------------------------------- full-coverage workflow→contract
# Round 2 #1: the reworked full-coverage flow (single writer, two memo
# language rounds, one revision) must still satisfy dalton_check_done. The
# real workflow.js runs against a host that writes every artifact it would
# leave on disk; run_check_done then audits exactly those files.

FC_REPO_ROOT = Path(__file__).resolve().parents[3]
FC_MEMO = """# 虚拟公司（TEST）投资备忘录

## 摘要

锚点：TEST｜2026-10-23｜股价 100 美元｜当前建议：观察。2Q26 收入同比增长 18%，OPM 13.2% [引用1]。

## 公司与商业模式

公司靠订阅赚钱，margin 来自切换成本。2Q26 续费率 95% [引用1]。

## 行业与竞争

行业分散，前三家合计份额 30% [引用2]。

## 业务质量

### Good Business：高切换成本支撑订阅续费与高回报

2Q26 续费率 95%，详见「公司与商业模式」[引用1]。

### Good People：创始人执掌且指引一贯稳健

详见「管理层」[引用1]。

### Good Price：现价隐含合理增长预期

详见「财务预测与估值」[引用3]。

### 综合判断

| 维度 | 评级 | 一句理由 |
|---|---|---|
| Good Business | 强 | 订阅续费率 95% [引用1] |
| Good People | 强 | 创始人执掌且指引稳健 [引用1] |
| Good Price | 合理 | 现价隐含合理增长 [引用3] |

好生意、好团队且价格合理，对应观察。

## 核心投资逻辑与争议

市场认为增长见顶 [引用2]；我们不同，因为新客户结构变了 [引用1]。

## 财务预测与估值

Base 目标价 120 美元，上行/下行 2:1 [引用3]。

## 风险

大客户流失：单一客户占收入 20%，丢单直接砍利润 [引用1]。

## 管理层

CEO 创始人，指引历来保守 [引用1]。

## 跟踪

季度净增客户数跌破 X 即证伪 [假设]。

## 附录

计算明细。

## 引用

[引用1]: f:rev_q8 （数字底表｜最近一季收入｜2Q26｜research/2026-10-23-fc/facts.md）
[引用2]: evidence:E-20261023-01 （法定财报｜虚拟公司｜FY2025 10-K｜2026-02-01｜accession 000000000-26-000001）
[引用3]: model:model/META-model-v01.xlsx!Scenarios!C12 （本方模型｜Base 目标价｜2026-10-23｜model/META-model-v01.xlsx）
"""

_PASS_VERDICT = {
    "verdict": "pass",
    "summary": "通过",
    "items": _nine_items(),
    "must_fix": [],
}


class _FcRunHost:
    """Answers the real full-coverage workflow's dispatches and records the
    files each child would leave behind in ``files`` (side effects only the
    real tools would perform: writing artifacts, check_language records)."""

    def __init__(self) -> None:
        self.files: dict[str, str] = {}
        self.labels: list[str] = []
        self.review_sha: str | None = None

    # -- helpers ---------------------------------------------------------
    def _sha(self, path: str) -> str:
        return _draft_hash(self.files[path])

    def _out(self, path: str, summary: str = "done") -> dict[str, Any]:
        return {"files": [path], "summary": summary, "sha256": self._sha(path)}

    def _append_round(self, path: str, round_no: int) -> None:
        sidecar = f"{path}.language.json"
        doc = json.loads(self.files[sidecar]) if sidecar in self.files else {"draft": path, "rounds": []}
        doc["rounds"].append(
            {
                "round": round_no,
                "draft_sha256": self._sha(path),
                "model": "test-review-model",
                "generated_at": "2026-10-23T00:00:00Z",
                "issues": [],
                "dropped_quotes": 0,
            }
        )
        self.files[sidecar] = json.dumps(doc, ensure_ascii=False)

    def _two_round_sidecar(self, path: str) -> None:
        self._append_round(path, 1)
        self._append_round(path, 2)

    # -- host protocol ---------------------------------------------------
    async def agent(self, prompt: str, opts: dict[str, Any]) -> Any:
        label = str(opts.get("label") or "")
        await asyncio.sleep(0)
        self.labels.append(label)
        R = "research/2026-10-23-fc"
        if label == "数字底表":
            self.files[f"{R}/facts.md"] = (
                "<!-- FACTS-LEDGER\n{\"ledger\": [{\"key\": \"rev_q8\", \"value\": \"18%\"}]}\n-->\n\n"
                + "底表内容：" * 60
            )
            return self._out(f"{R}/facts.md")
        if label == "frame":
            self.files[f"{R}/questions.md"] = "# 虚拟公司 12 问研究提纲\n\n" + "问题与取证安排：" * 30
            return self._out(f"{R}/questions.md")
        if label.startswith("支线 "):
            k = label.split(" ")[1].lower()
            self.files[f"{R}/e{k}.md"] = f"# 支线 {k.upper()}\n\n" + "取证内容：" * 40 + "\n<!-- 完成 -->"
            return self._out(f"{R}/e{k}.md")
        if label == "支线核验":
            paths = [
                line[2:].split("（")[0].strip()
                for line in prompt.splitlines()
                if line.startswith("- ") and "|" not in line
            ]
            return {"files": [f"{p}|ok" for p in paths]}
        if label == "建模准备":
            self.files[f"{R}/model_dump/META-fingerprint.json"] = '{"schema_version": 2}'
            return {
                "files": [f"{R}/model_dump/META-fingerprint.json"],
                "summary": "指纹提取完成",
                "mode": "build",
                "baseline_path": None,
                "baseline_sha256": None,
                "fingerprint_path": f"{R}/model_dump/META-fingerprint.json",
                "consensus_path": "data/consensus/2026-10-23_0900.json",
                "baseline_health_warning": None,
            }
        if label == "读取运行ID":
            return {"run_id": "task-run-1"}
        if label == "模型构建与落盘":
            self.files["model/META-model-v01.xlsx"] = "x" * 1200
            return {
                "files": ["model/META-model-v01.xlsx"],
                "summary": "模型构建与落盘完成",
                "candidate_path": "model/META-model-v01.xlsx",
                "model_sha256": _draft_hash(self.files["model/META-model-v01.xlsx"]),
                "recalc_status": "ok",
            }
        if label == "一致预期对照":
            self.files[f"{R}/model_dump/consensus-diff.md"] = "# consensus diff\n"
            self.files[f"{R}/model_dump/consensus-diff.json"] = "{}"
            return {
                "files": [
                    "model/META-model-v01.xlsx",
                    f"{R}/model_dump/consensus-diff.md",
                    f"{R}/model_dump/consensus-diff.json",
                ],
                "summary": "一致预期对照完成",
                "candidate_path": "model/META-model-v01.xlsx",
                "model_sha256": _draft_hash(self.files["model/META-model-v01.xlsx"]),
                "recalc_status": "ok",
                "consensus_status": "ok",
                "consensus_diff_generated": True,
            }
        if label == "模型本轮范围检查":
            model_sha = _draft_hash(self.files["model/META-model-v01.xlsx"])
            self.files[f"{R}/model_dump/model-check.md"] = "# model check\n"
            self.files[f"{R}/model_dump/model-review-pack.md"] = "# review pack\n"
            self.files[f"{R}/model_dump/model-verification.json"] = json.dumps(
                {
                    "schema_version": 2,
                    "workflow": "full-coverage",
                    "mode": "build",
                    "ticker": "META",
                    "run_id": "task-run-1",
                    "final_status": "pass",
                    "fix_rounds": 0,
                    "failed_stages": [],
                    "final_model_path": "model/META-model-v01.xlsx",
                    "final_model_sha256": model_sha,
                    "rounds": [],
                },
                ensure_ascii=False,
            )
            return {
                "files": [
                    f"{R}/model_dump/model-check.md",
                    f"{R}/model_dump/model-review-pack.md",
                    f"{R}/model_dump/model-verification.json",
                ],
                "summary": "本轮范围检查 0 actionable",
                "readable": True,
                "final_status": "pass",
                "model_sha256": model_sha,
                "actionable_count": 0,
                "actionable_issues": [],
                "baseline_legacy_issues": [],
                "missing_evidence_issues": [],
                "not_applicable_issues": [],
                "missing_required_sheets": [],
                "remaining_issues_path": None,
                "summary_10lines": "v01 pass",
            }
        if label == "绑定输出路径":
            return {
                "files": [f"{R}/model_dump/planned-output.json"],
                "summary": "bound v01",
                "next_path": "model/META-model-v01.xlsx",
            }
        if label == "核验候选落盘":
            return {
                "path": "model/META-model-v01.xlsx",
                "exists": True,
                "readable": True,
                "model_sha256": _draft_hash(self.files["model/META-model-v01.xlsx"]),
                "run_matched": True,
            }
        if label == "完整覆盖页签核验":
            return {
                "path": "model/META-model-v01.xlsx",
                "status": "complete",
                "sheet_names": [
                    "README & Changelog",
                    "Cover",
                    "Facts",
                    "Revenue Model",
                    "Income Statement",
                    "Cash Flow Statement",
                    "Balance Sheet",
                    "Scenarios",
                    "Guidance vs Actual",
                    "Street vs House",
                    "DCF Inputs",
                    "DCF",
                    "Sensitivity Analysis",
                    "Comparable Companies",
                    "Valuation Summary",
                    "Checks",
                ],
                "missing_required_sheets": [],
                "summary": "all required sheets present",
            }
        if label == "memo 探测":
            m = re.search(r"f='([^']+)'", prompt)
            return {"files": [f"{m.group(1)}|absent"]}
        if label == "成稿":
            self.files["drafts/2026-10-23-memo.md"] = FC_MEMO
            return self._out("drafts/2026-10-23-memo.md", "成稿，validate 0 FAIL")
        if label == "语言审查 1":
            memo = "drafts/2026-10-23-memo.md"
            self._append_round(memo, 1)
            self.files[memo] = self.files[memo] + "\n（按第 1 轮清单完成语言修改。）\n"
            return self._out(memo, "按清单修改完成")
        if label == "笔记语言审查":
            for rel in (
                f"{R}/facts.md",
                f"{R}/questions.md",
                f"{R}/ea.md",
                f"{R}/eb.md",
                f"{R}/ec.md",
                f"{R}/ed.md",
            ):
                self._two_round_sidecar(rel)
            return {"files": [f"{R}/facts.md"], "summary": "笔记两轮完成"}
        if label == "语言审查 2":
            memo = "drafts/2026-10-23-memo.md"
            self._append_round(memo, 2)
            return self._out(memo, "终稿无需再改")
        if opts.get("agentType") == "dalton-reviewer":
            m = re.search(r"sha256：([0-9a-f]{64})", prompt)
            if m:
                self.review_sha = m.group(1)
            verdict = json.loads(json.dumps(_PASS_VERDICT))
            m_files = re.search(r"必须声明实际检查的全部文件\s*`(\[[^\]]*\])`", prompt)
            if m_files:
                verdict["files"] = json.loads(m_files.group(1))
            return verdict
        if label.startswith("解析"):
            return {"path": "model/META-model-v01.xlsx", "sha256": _draft_hash(self.files["model/META-model-v01.xlsx"])}
        if label == "知识层修订草案":
            self.files[f"{R}/knowledge-revision.json"] = json.dumps(
                {"thesis": {"ops": [{"op": "set", "value": "x" * 40}]}}, ensure_ascii=False
            )
            return self._out(f"{R}/knowledge-revision.json")
        if label == "产物核验":
            paths = [
                line[2:].strip()
                for line in prompt.splitlines()
                if line.startswith("- ") and "|" not in line
            ]

            def _norm(p: str) -> str:
                return p[2:] if p.startswith("./") else p

            return {
                "files": [
                    f"{p}|{self._sha(_norm(p))}" if _norm(p) in self.files else p for p in paths
                ]
            }
        return {"files": ["x"], "summary": "s", "sha256": "a" * 64}

    def phase(self, title: str) -> None:
        pass

    def log(self, message: str) -> None:
        pass


@pytest.mark.asyncio
async def test_full_coverage_workflow_run_satisfies_check_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reworked full-coverage flow end to end: the real workflow.js runs
    (single writer, two memo language rounds, no revision this run), the
    driver-side records are written the way the real driver would, and
    dalton_check_done reports done over exactly those artifacts."""
    from harness.agent.middleware.background_subagent.workflow.engine import (
        WorkflowHost,
        WorkflowLimits,
        run_workflow_script,
    )

    host = _FcRunHost()
    spec_host = create_autospec(WorkflowHost, instance=True)
    spec_host.agent.side_effect = host.agent
    spec_host.phase.side_effect = host.phase
    spec_host.log.side_effect = host.log
    from harness.agent.middleware.background_subagent.workflow.prebuilt import (
        read_assembled_workflow_file,
    )

    script = read_assembled_workflow_file(FC_REPO_ROOT / "workflows" / "full-coverage" / "workflow.js")
    outcome = await run_workflow_script(
        script, PARAMS, spec_host, WorkflowLimits(memory_limit_mb=64, cpu_budget_s=10.0)
    )
    assert outcome.status == "completed", outcome.error
    run_result = outcome.result
    assert run_result["ok"] is True, run_result["incomplete"]
    assert run_result["language_done"] is True
    assert "成稿" in host.labels and "语言审查 2" in host.labels
    assert "修订 1" not in host.labels  # the review passed on the first try

    # Driver-side records the real driver/journal would leave: the run's
    # status + the last reviewer pass binding the final draft hash, and the
    # main agent's check_draft audit sidecar for the closing contract.
    files = dict(host.files)
    memo_sha = _draft_hash(files["drafts/2026-10-23-memo.md"])
    assert host.review_sha == memo_sha
    files[".agents/threads/short-1/workflows/task-run-1/status.json"] = json.dumps(
        {"run_id": "task-run-1", "name": "full-coverage", "status": "completed", "updated_at": 2.0}
    )
    files[".agents/threads/short-1/workflows/task-run-1/journal/建模准备.json"] = json.dumps(
        {
            "label": "建模准备",
            "dispatches": [
                {
                    "label": "建模准备",
                    "status": "ok",
                    "seq": 3,
                    "recorded_at": 1.5,
                    "result": {
                        "files": ["research/2026-10-23-fc/model_dump/META-fingerprint.json"],
                        "summary": "指纹提取完成",
                        "mode": "build",
                    },
                }
            ],
        },
        ensure_ascii=False,
    )
    files[".agents/threads/short-1/workflows/task-run-1/journal/独立审稿.json"] = json.dumps(
        {
            "label": "独立审稿",
            "dispatches": [
                {
                    "label": "独立审稿",
                    "status": "ok",
                    "seq": 7,
                    "recorded_at": 2.0,
                    "draft_sha256": memo_sha,
                    "result": _PASS_VERDICT,
                }
            ],
        },
        ensure_ascii=False,
    )
    files["drafts/2026-10-23-memo.audit.md"] = (
        "# 数字核验报告\n- **草稿哈希**：`" + memo_sha[:16] + "…`\n"
    )

    _patch_knowledge(monkeypatch, ["company", "thesis", "debate", "drivers", "management", "models"])
    _patch_verdicts(monkeypatch, [_verdict_row("THESIS_STRENGTHENED")])

    result = await run_check_done(
        workflow="full-coverage",
        params=PARAMS,
        backend=_make_backend(files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert result["done"], result["missing"]


@pytest.mark.asyncio
async def test_model_readability_validator_rejects_missing_or_corrupt_and_passes_valid_xlsx(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Modeling v2 P0-b: company-model, full-coverage, and earnings-deep-update
    completion contracts run `model_check.py verify-done` (which checks workbook
    readability via `model_readable.py` plus terminal ledger closure). Real openpyxl
    workbooks pass; missing files, valid ZIPs with corrupt worksheet XML, and non-ZIP
    files all fail both directly and through `run_check_done`."""
    import hashlib
    import shutil
    import subprocess
    import sys
    import zipfile

    import openpyxl

    from src.dalton.workflows.contracts import load_workflow_contract, render_command

    scripts_src_dir = (
        FC_REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"
    )
    run_env = {
        **os.environ,
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ.get('PATH', '')}",
    }

    def _install_scripts(workspace: Path) -> None:
        dst_dir = workspace / ".agents" / "skills" / "dalton-model" / "scripts"
        dst_dir.mkdir(parents=True, exist_ok=True)
        for src in scripts_src_dir.glob("*.py"):
            shutil.copyfile(src, dst_dir / src.name)

    def _write_real_openpyxl_xlsx(target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Model"
        ws["A1"] = "Metric"
        ws["B1"] = "2026E"
        ws["A2"] = "Revenue"
        ws["B2"] = 1000
        ws2 = wb.create_sheet("Checks")
        ws2["A1"] = "Check"
        ws2["B1"] = "OK"
        for sh_extra in ("Facts", "Guidance vs Actual", "Street vs House"):
            ws_e = wb.create_sheet(sh_extra)
            ws_e["A1"] = sh_extra
        wb.save(target)

    def _write_corrupt_sheet_xml_zip(target: Path) -> None:
        _write_real_openpyxl_xlsx(target)
        with zipfile.ZipFile(target, "r") as zin:
            entries = [(info, zin.read(info.filename)) for info in zin.infolist()]
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for info, data in entries:
                if info.filename == "xl/worksheets/sheet1.xml":
                    zout.writestr(info.filename, b"<worksheet><sheetData><row><unclosed>")
                else:
                    zout.writestr(info.filename, data)

    def _write_ledger_for(workspace: Path, wf_name: str, research_rel: str, model_path: Path) -> Path:
        rdir = workspace / research_rel
        dump = rdir / "model_dump"
        dump.mkdir(parents=True, exist_ok=True)
        sha = hashlib.sha256(model_path.read_bytes()).hexdigest() if model_path.is_file() else "0" * 64
        rem = dump / "remaining-issues.md"
        rem.write_text(
            f"> - `[阶段降级记录]` failed_stages: check, consensus (candidate `{sha[:12]}`)\n",
            encoding="utf-8",
        )
        if wf_name == "earnings-deep-update":
            (rdir / "mapping.md").write_text("映射内容" * 30, encoding="utf-8")
            (rdir / "model-delta.md").write_text("变动拆解" * 30, encoding="utf-8")
        ledger_path = dump / "model-verification.json"
        ledger_path.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "workflow": wf_name,
                    "mode": "update",
                    "ticker": "META",
                    "run_id": None,
                    "calc_engine": "libreoffice",
                    "independent_verify": False,
                    "enabled_stages": ["check", "consensus"],
                    "fix_rounds": 0,
                    "failed_stages": ["check", "consensus"],
                    "rounds": [
                        {
                            "round_index": 1,
                            "kind": "modeling",
                            "candidate_path": "model/META-model-v01.xlsx",
                            "model_sha256": sha,
                            "failed_stages": ["check", "consensus"],
                            "evidence": {},
                        }
                    ],
                    "final_status": "delivered_with_open_issues",
                    "final_model_path": "model/META-model-v01.xlsx",
                    "final_model_sha256": sha,
                    "remaining_issues_path": f"{research_rel}/model_dump/remaining-issues.md",
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return ledger_path

    wf_cases = (
        ("company-model", {"ticker": "META", "workspace_dir": ".", "as_of": "2026-10-28"}, "research/2026-10-28-model-META"),
        ("full-coverage", {"ticker": "META", "workspace_dir": ".", "as_of": "2026-10-28"}, "research/2026-10-28-fc"),
        (
            "earnings-deep-update",
            {"ticker": "META", "quarter": "FY26Q3", "workspace_dir": ".", "release_date": "2026-10-28"},
            "research/2026-10-28-deep-FY26Q3",
        ),
    )

    def _run_validator(workflow_name: str, params_map: dict[str, str], workspace: Path) -> subprocess.CompletedProcess[str]:
        contract = load_workflow_contract(workflow_name)
        cmds = [
            render_command(v["command"], params_map)
            for stage in contract["stages"]
            for v in stage.get("validators") or []
            if "model_check.py verify-done" in v.get("command", "")
        ]
        assert len(cmds) == 1, (workflow_name, cmds)
        extra_flags = " --manual --expected-mode update" if workflow_name == "full-coverage" else " --manual"
        return subprocess.run(
            ["bash", "-c", cmds[0] + extra_flags],
            cwd=workspace,
            env=run_env,
            capture_output=True,
            text=True,
            check=False,
        )

    for wf, pmap, r_rel in wf_cases:
        ws_dir = tmp_path / wf
        ws_dir.mkdir(parents=True, exist_ok=True)
        _install_scripts(ws_dir)
        xlsx_path = ws_dir / "model" / "META-model-v01.xlsx"

        # 1. Missing model file -> validator exits non-zero
        _write_ledger_for(ws_dir, wf, r_rel, xlsx_path)
        res_missing = _run_validator(wf, pmap, ws_dir)
        assert res_missing.returncode != 0, wf

        # 2. Non-ZIP file -> validator exits non-zero
        xlsx_path.parent.mkdir(parents=True, exist_ok=True)
        xlsx_path.write_bytes(b"not-a-valid-xlsx" * 100)
        _write_ledger_for(ws_dir, wf, r_rel, xlsx_path)
        res_non_zip = _run_validator(wf, pmap, ws_dir)
        assert res_non_zip.returncode != 0, wf

        # 3. Valid ZIP whose worksheet XML is corrupt -> validator exits non-zero
        _write_corrupt_sheet_xml_zip(xlsx_path)
        _write_ledger_for(ws_dir, wf, r_rel, xlsx_path)
        res_bad_xml = _run_validator(wf, pmap, ws_dir)
        assert res_bad_xml.returncode != 0 and "XML" in (res_bad_xml.stdout + res_bad_xml.stderr), (wf, res_bad_xml.stdout, res_bad_xml.stderr)

        # 4. Real openpyxl workbook -> validator exits zero
        _write_real_openpyxl_xlsx(xlsx_path)
        _write_ledger_for(ws_dir, wf, r_rel, xlsx_path)
        res_ok = _run_validator(wf, pmap, ws_dir)
        assert res_ok.returncode == 0, (wf, res_ok.stdout, res_ok.stderr)

    # Wire the real model_check.py verify-done validator through run_check_done with a real workspace_dir
    check_ws = tmp_path / "check_done_ws"
    check_ws.mkdir(parents=True, exist_ok=True)
    _install_scripts(check_ws)
    check_xlsx = check_ws / "model" / "META-model-v01.xlsx"
    deep_r = "research/2026-10-28-deep-FY26Q3"

    def _build_check_backend(ledger_text: str) -> Any:
        base_files = {
            "drafts/2026-10-28-deep-FY26Q3.md": "深度" * 300,
            f"{deep_r}/reconcile.md": "对账" * 50,
            f"{deep_r}/reconcile.json": '{"wrong": 0, "partial": 0}',
            f"{deep_r}/thesis-calibration.md": "校准" * 100,
            f"{deep_r}/management-delta.md": "指引" * 50,
            f"{deep_r}/knowledge-revision.json": '{"thesis": {}}',
            f"{deep_r}/mapping.md": "映射" * 50,
            f"{deep_r}/model-delta.md": "模型增量" * 50,
            f"{deep_r}/model_dump/model-verification.json": ledger_text,
            "model/META-model-v01.xlsx": "x" * 1200,
        }
        b = _make_backend(base_files)
        b.workspace_dir = str(check_ws)
        orig_exec = b.aexecute.side_effect

        async def _exec_with_real_verify_done(command: str, *, timeout: int | None = None) -> Any:
            if "model_check.py verify-done" in command:
                proc = subprocess.run(
                    ["bash", "-c", command],
                    cwd=check_ws,
                    env=run_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )

                class _Resp:
                    def __init__(self, out: str, rc: int) -> None:
                        self.output = out
                        self.exit_code = rc

                return _Resp(proc.stdout + proc.stderr, proc.returncode)
            return await orig_exec(command, timeout=timeout)

        b.aexecute.side_effect = _exec_with_real_verify_done
        return b

    _patch_knowledge(monkeypatch, ["thesis", "debate", "drivers", "management", "models"])
    _patch_verdicts(monkeypatch, [_verdict_row("NO_CHANGE", trigger_kind="earnings")])
    deep_params = {
        "ticker": "META",
        "quarter": "FY26Q3",
        "workspace_dir": ".",
        "release_date": "2026-10-28",
        "model_path": "model/META-model-v01.xlsx",
        "manual": True,
    }

    # Non-ZIP file fails check_done validator
    check_xlsx.parent.mkdir(parents=True, exist_ok=True)
    check_xlsx.write_bytes(b"corrupt-bytes" * 120)
    lp = _write_ledger_for(check_ws, "earnings-deep-update", deep_r, check_xlsx)
    res_non_zip_cd = await run_check_done(
        workflow="earnings-deep-update",
        params=deep_params,
        backend=_build_check_backend(lp.read_text(encoding="utf-8")),
        workspace_id=WS,
    )
    assert not res_non_zip_cd["done"]
    assert any("校验未通过" in item for item in res_non_zip_cd["missing"]), res_non_zip_cd["missing"]

    # Valid ZIP with corrupt worksheet XML also fails check_done validator
    _write_corrupt_sheet_xml_zip(check_xlsx)
    lp = _write_ledger_for(check_ws, "earnings-deep-update", deep_r, check_xlsx)
    res_bad_xml_cd = await run_check_done(
        workflow="earnings-deep-update",
        params=deep_params,
        backend=_build_check_backend(lp.read_text(encoding="utf-8")),
        workspace_id=WS,
    )
    assert not res_bad_xml_cd["done"]
    assert any("校验未通过" in item for item in res_bad_xml_cd["missing"]), res_bad_xml_cd["missing"]

    # Real openpyxl workbook passes check_done validator
    _write_real_openpyxl_xlsx(check_xlsx)
    lp = _write_ledger_for(check_ws, "earnings-deep-update", deep_r, check_xlsx)
    res_valid_cd = await run_check_done(
        workflow="earnings-deep-update",
        params=deep_params,
        backend=_build_check_backend(lp.read_text(encoding="utf-8")),
        workspace_id=WS,
    )
    assert not any("校验未通过" in item for item in res_valid_cd["missing"]), res_valid_cd["missing"]

    # R2 #6a: Tampering ledger workflow to "company-model" on earnings-deep-update is caught by --expected-workflow
    tampered_doc = json.loads(lp.read_text(encoding="utf-8"))
    tampered_doc["workflow"] = "company-model"
    tampered_text = json.dumps(tampered_doc, ensure_ascii=False)
    lp.write_text(tampered_text, encoding="utf-8")
    res_tampered_wf = await run_check_done(
        workflow="earnings-deep-update",
        params=deep_params,
        backend=_build_check_backend(tampered_text),
        workspace_id=WS,
    )
    assert not res_tampered_wf["done"]
    assert any("校验未通过" in item and "workflow mismatch" in item for item in res_tampered_wf["missing"]), res_tampered_wf["missing"]


@pytest.mark.asyncio
async def test_p0b_r2_check_done_anti_bypass_args_model_path_and_nonexistent_run_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 #6b & #6c:
    - earnings-deep-update modeling branch is decided by args.json; omitting model_path
      still enforces modeling + models doc, passing null or conflicting model_path fails.
    - explicit run_id MUST locate this thread's completed run dir + status.json; missing
      directory or non-terminal status fails without falling back to manual window."""
    _patch_knowledge(monkeypatch, ["thesis", "debate", "drivers", "management"])
    _patch_verdicts(monkeypatch, [_verdict_row("NO_CHANGE", trigger_kind="earnings")])

    r_rel = "research/2026-10-28-deep-FY26Q3"
    run_dir = ".agents/threads/short-de/workflows/run-deep-args"
    draft_path = "drafts/2026-10-28-deep-FY26Q3.md"
    draft_text = "# META 深度点评\n" + ("正文内容" * 200)
    base_files = _with_full_language_sidecars(
        {
            draft_path: draft_text,
            f"{r_rel}/thesis-calibration.md": "校准结论" * 40,
            f"{r_rel}/management-delta.md": "指引兑现" * 25,
            f"{r_rel}/reconcile.md": "对账说明" * 25,
            f"{r_rel}/reconcile.json": json.dumps({"wrong": 0, "partial": 0}),
            f"{r_rel}/knowledge-revision.json": json.dumps({"thesis": {"ops": []}, "pad": "x" * 40}),
            "research/push/2026-10-28-earnings-deep-FY26Q3.md": "推送稿" * 40,
            f"{run_dir}/status.json": json.dumps(
                {"run_id": "run-deep-args", "name": "earnings-deep-update", "status": "completed", "updated_at": 100.0}
            ),
            f"{run_dir}/args.json": json.dumps(
                {
                    "ticker": "META",
                    "quarter": "FY26Q3",
                    "workspace_dir": ".",
                    "release_date": "2026-10-28",
                    "model_path": "model/META-model-v01.xlsx",
                }
            ),
            f"{run_dir}/journal/审稿.json": json.dumps(
                {
                    "label": "审稿",
                    "dispatches": [
                        {
                            "label": "审稿",
                            "status": "ok",
                            "seq": 1,
                            "recorded_at": 50.0,
                            "draft_sha256": _draft_hash(draft_text),
                            "result": {"verdict": "pass", "summary": "ok", "items": _nine_items(), "must_fix": []},
                        }
                    ],
                },
                ensure_ascii=False,
            ),
        }
    )

    # 1a. Omitting model_path at closing STILL enforces modeling stage + models doc from args.json
    res_omit = await run_check_done(
        workflow="earnings-deep-update",
        params={"ticker": "META", "quarter": "FY26Q3", "workspace_dir": ".", "release_date": "2026-10-28"},
        backend=_make_backend(base_files),
        workspace_id=WS,
        run_id="run-deep-args",
        thread_id="short-deep-uuid",
    )
    assert not res_omit["done"]
    assert any("model-verification.json" in m for m in res_omit["missing"]), res_omit["missing"]
    assert any("models" in m for m in res_omit["missing"]), res_omit["missing"]

    # 1b. Explicitly passing model_path=None conflicts with args.json
    res_null = await run_check_done(
        workflow="earnings-deep-update",
        params={
            "ticker": "META",
            "quarter": "FY26Q3",
            "workspace_dir": ".",
            "release_date": "2026-10-28",
            "model_path": None,
        },
        backend=_make_backend(base_files),
        workspace_id=WS,
        run_id="run-deep-args",
        thread_id="short-deep-uuid",
    )
    assert not res_null["done"]
    assert any("args.json" in m and "冲突" in m for m in res_null["missing"]), res_null["missing"]

    # 1c. Passing a different model_path conflicts with args.json
    res_diff = await run_check_done(
        workflow="earnings-deep-update",
        params={
            "ticker": "META",
            "quarter": "FY26Q3",
            "workspace_dir": ".",
            "release_date": "2026-10-28",
            "model_path": "model/OTHER-model-v01.xlsx",
        },
        backend=_make_backend(base_files),
        workspace_id=WS,
        run_id="run-deep-args",
        thread_id="short-deep-uuid",
    )
    assert not res_diff["done"]
    assert any("args.json" in m and "冲突" in m for m in res_diff["missing"]), res_diff["missing"]

    # 1d. Launch had NO model_path, caller passes model_path -> conflict
    no_model_files = dict(base_files)
    no_model_files[f"{run_dir}/args.json"] = json.dumps(
        {"ticker": "META", "quarter": "FY26Q3", "workspace_dir": ".", "release_date": "2026-10-28"}
    )
    res_extra = await run_check_done(
        workflow="earnings-deep-update",
        params={
            "ticker": "META",
            "quarter": "FY26Q3",
            "workspace_dir": ".",
            "release_date": "2026-10-28",
            "model_path": "model/META-model-v01.xlsx",
        },
        backend=_make_backend(no_model_files),
        workspace_id=WS,
        run_id="run-deep-args",
        thread_id="short-deep-uuid",
    )
    assert not res_extra["done"]
    assert any("args.json" in m and "冲突" in m for m in res_extra["missing"]), res_extra["missing"]

    # 2. Explicit run_id whose run directory does NOT exist must fail (never fall back to manual window!)
    _patch_knowledge(monkeypatch, ["models"])
    forged_files = {
        "research/2026-10-28-model-META/model_dump/model-verification.json": json.dumps(
            {
                "schema_version": 2,
                "workflow": "company-model",
                "ticker": "META",
                "run_id": "run-ghost-404",
                "final_status": "delivered_with_open_issues",
                "fix_rounds": 0,
                "failed_stages": ["check", "consensus"],
                "final_model_path": "model/META-model-v01.xlsx",
                "final_model_sha256": "a" * 64,
                "rounds": [],
            }
        )
    }
    res_ghost = await run_check_done(
        workflow="company-model",
        params={"ticker": "META", "workspace_dir": ".", "as_of": "2026-10-28"},
        backend=_make_backend(forged_files),
        workspace_id=WS,
        run_id="run-ghost-404",
        thread_id="short-ghost",
    )
    assert not res_ghost["done"]
    assert any("run-ghost-404" in m and "不得退回手动窗口" in m for m in res_ghost["missing"]), res_ghost["missing"]

    # 3. Explicit run_id whose status.json is non-terminal ("running" or "failed") also fails
    unfinished_files = dict(forged_files)
    unfinished_files[".agents/threads/short-gh/workflows/run-ghost-404/status.json"] = json.dumps(
        {"run_id": "run-ghost-404", "name": "company-model", "status": "failed", "updated_at": 100.0}
    )
    res_failed_status = await run_check_done(
        workflow="company-model",
        params={"ticker": "META", "workspace_dir": ".", "as_of": "2026-10-28"},
        backend=_make_backend(unfinished_files),
        workspace_id=WS,
        run_id="run-ghost-404",
        thread_id="short-ghost",
    )
    assert not res_failed_status["done"]
    assert any("非 completed" in m for m in res_failed_status["missing"]), res_failed_status["missing"]


# --- Batch 5b: two freshness metrics on coverage board & 3 completion checks ---


@pytest.mark.asyncio
async def test_b5b_coverage_board_two_freshness_no_change_vs_scenario_version_increment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Batch 5b #1 (and Round 2 #2, #3, #6, #7, #8):
    - A company with only NO_CHANGE verdicts recently has a fresh last_scan_at
      and a stale last_revaluation_at (scan_only_stale=True);
    - A company whose thesis.underwriting.scenario_version incremented recently
      has both last_scan_at and last_revaluation_at fresh (scan_only_stale=False);
    - The first historical thesis version does NOT count as a scenario_version
      increment regardless of its scenario_version value (and any non-schema
      underwriting.scenario_version_updated_at field is ignored);
    - Same-day multiple verdicts (09:00 THESIS_STRENGTHENED, 16:00 NO_CHANGE)
      sort by full timestamp: last_scan_at takes 16:00 (and last_verdict
      summary/thread_id follow the 16:00 row), while last_revaluation_at takes
      09:00;
    - Scheduled candidates must state which decision changes when resolved
      (decision_impact); items without one are not scheduled, and
      dalton_record_plan rejects dispatches when decision_impact is '无' or when
      both decision_impact and why are omitted.
    """
    from psycopg import AsyncConnection, AsyncCursor

    from src.dalton.autonomy import board as board_mod
    from src.dalton.database import plans as plans_db
    from src.dalton.tools import director_tools as dt_mod

    # Direct unit check for _extract_scenario_version_increment_at (Item 8):
    # first historical version with scenario_version=3 does NOT count; only an
    # increase over a previous version counts.
    assert (
        board_mod._extract_scenario_version_increment_at(
            [
                {
                    "version_no": 1,
                    "content": {
                        "underwriting": {
                            "scenario_version": 3,
                            "scenario_version_updated_at": "2026-11-03T11:00:00+00:00",
                        }
                    },
                    "created_at": "2026-11-03T11:00:00+00:00",
                }
            ]
        )
        is None
    )
    assert (
        board_mod._extract_scenario_version_increment_at(
            [
                {
                    "version_no": 1,
                    "content": {"underwriting": {"scenario_version": 2}},
                    "created_at": "2026-09-01T10:00:00+00:00",
                },
                {
                    "version_no": 2,
                    "content": {"underwriting": {"scenario_version": 2}},
                    "created_at": "2026-10-01T10:00:00+00:00",
                },
                {
                    "version_no": 3,
                    "content": {"underwriting": {"scenario_version": 3}},
                    "created_at": "2026-11-03T11:00:00+00:00",
                },
            ]
        )
        == "2026-11-03T11:00:00+00:00"
    )

    cur = create_autospec(AsyncCursor, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = None

    last_sql: dict[str, str] = {"sql": ""}
    executed_queries: list[tuple[str, Any]] = []

    async def _exec(sql: str, params: Any = None) -> None:
        norm_sql = " ".join(str(sql).split())
        last_sql["sql"] = norm_sql
        executed_queries.append((norm_sql, params))

    cur.execute.side_effect = _exec

    from zoneinfo import ZoneInfo

    today_str = (
        datetime.now(ZoneInfo(board_mod.get_dalton_settings().timezone))
        .date()
        .isoformat()
    )
    old_reval_str = "2026-09-01"

    def _fetchall() -> list[dict[str, Any]]:
        sql = last_sql["sql"]
        if "FROM workspaces" in sql:
            return [
                {
                    "workspace_id": "ws-no-change",
                    "user_id": "u1",
                    "name": "META",
                    "description": "",
                    "status": "active",
                    "updated_at": None,
                },
                {
                    "workspace_id": "ws-sv-inc",
                    "user_id": "u1",
                    "name": "NVDA",
                    "description": "",
                    "status": "active",
                    "updated_at": None,
                },
                {
                    "workspace_id": "ws-same-day",
                    "user_id": "u1",
                    "name": "GOOGL",
                    "description": "",
                    "status": "active",
                    "updated_at": None,
                },
                {
                    "workspace_id": "ws-first-only",
                    "user_id": "u1",
                    "name": "AMZN",
                    "description": "",
                    "status": "active",
                    "updated_at": None,
                },
            ]
        if "LAG(" in sql and "dalton_knowledge_versions" in sql:
            # Lightweight window-function query: only ws-sv-inc had sv > prev_sv
            return [
                {
                    "workspace_id": "ws-sv-inc",
                    "version_no": 2,
                    "scenario_version": 2,
                    "prev_scenario_version": 1,
                    "created_at": datetime.fromisoformat(f"{today_str}T11:00:00+00:00"),
                }
            ]
        if "dalton_knowledge_versions" in sql:
            # DISTINCT ON (workspace_id, doc_key) latest version per doc
            return [
                {
                    "workspace_id": "ws-no-change",
                    "doc_key": "company",
                    "version_no": 1,
                    "content": {"ticker": "META", "name": "Meta"},
                    "created_at": f"{old_reval_str}T10:00:00+00:00",
                },
                {
                    "workspace_id": "ws-no-change",
                    "doc_key": "thesis",
                    "version_no": 1,
                    "content": {
                        "house_view": {"stance": "bullish", "conviction": "high"},
                        "underwriting": {"scenario_version": 1},
                    },
                    "created_at": f"{old_reval_str}T10:00:00+00:00",
                },
                {
                    "workspace_id": "ws-no-change",
                    "doc_key": "agenda",
                    "version_no": 1,
                    "content": {
                        "open_questions": [
                            {
                                "id": "Q-001",
                                "question": "Reels 广告负载率上限？",
                                "why": "决定是否将可执行度从 wait_evidence 上调为 actionable 并加仓",
                                "value": "high",
                                "urgency": "this_week",
                                "status": "open",
                            },
                            {
                                "id": "Q-002",
                                "question": "办公室装修细节？",
                                "why": "",
                                "value": "high",
                                "urgency": "now",
                                "status": "open",
                            },
                        ],
                        "next_validations": [],
                    },
                    "created_at": f"{today_str}T10:00:00+00:00",
                },
                {
                    "workspace_id": "ws-sv-inc",
                    "doc_key": "company",
                    "version_no": 1,
                    "content": {"ticker": "NVDA", "name": "NVIDIA"},
                    "created_at": f"{old_reval_str}T10:00:00+00:00",
                },
                {
                    "workspace_id": "ws-sv-inc",
                    "doc_key": "thesis",
                    "version_no": 2,
                    "content": {
                        "house_view": {"stance": "bullish", "conviction": "high"},
                        "underwriting": {"scenario_version": 2},
                    },
                    "created_at": f"{today_str}T11:00:00+00:00",
                },
                {
                    "workspace_id": "ws-sv-inc",
                    "doc_key": "agenda",
                    "version_no": 1,
                    "content": {
                        "open_questions": [
                            {
                                "id": "Q-001",
                                "question": "Blackwell 机架交付节奏？",
                                "why": "决定是否维持 bullish 方向与当前核心仓位",
                                "value": "high",
                                "urgency": "this_week",
                                "status": "open",
                            }
                        ],
                        "next_validations": [],
                    },
                    "created_at": f"{today_str}T11:00:00+00:00",
                },
                {
                    "workspace_id": "ws-same-day",
                    "doc_key": "company",
                    "version_no": 1,
                    "content": {"ticker": "GOOGL", "name": "Alphabet"},
                    "created_at": f"{old_reval_str}T10:00:00+00:00",
                },
                {
                    "workspace_id": "ws-same-day",
                    "doc_key": "thesis",
                    "version_no": 1,
                    "content": {
                        "house_view": {"stance": "bullish", "conviction": "medium"},
                        "underwriting": {"scenario_version": 1},
                    },
                    "created_at": f"{old_reval_str}T10:00:00+00:00",
                },
                {
                    "workspace_id": "ws-first-only",
                    "doc_key": "company",
                    "version_no": 1,
                    "content": {"ticker": "AMZN", "name": "Amazon"},
                    "created_at": f"{old_reval_str}T10:00:00+00:00",
                },
                {
                    "workspace_id": "ws-first-only",
                    "doc_key": "thesis",
                    "version_no": 1,
                    "content": {
                        "house_view": {"stance": "bullish", "conviction": "high"},
                        "underwriting": {
                            "scenario_version": 3,
                            "scenario_version_updated_at": f"{today_str}T11:00:00+00:00",
                        },
                    },
                    "created_at": f"{today_str}T11:00:00+00:00",
                },
            ]
        if "FROM dalton_verdicts" in sql:
            return [
                {
                    "workspace_id": "ws-no-change",
                    "verdict_id": "VER-2",
                    "verdict_at": datetime.fromisoformat(f"{today_str}T12:00:00+00:00"),
                    "word": "NO_CHANGE",
                    "trigger_kind": "agenda",
                    "trigger_ref": "s1",
                    "progress": "none",
                    "next_due": None,
                    "payload": {"summary": "例行扫描无变化"},
                    "conversation_thread_id": "t1",
                    "created_at": datetime.fromisoformat(f"{today_str}T12:00:00+00:00"),
                },
                {
                    "workspace_id": "ws-no-change",
                    "verdict_id": "VER-1",
                    "verdict_at": datetime.fromisoformat(f"{old_reval_str}T12:00:00+00:00"),
                    "word": "NEW_THESIS",
                    "trigger_kind": "initial",
                    "trigger_ref": "init",
                    "progress": "resolved",
                    "next_due": None,
                    "payload": {"summary": "初始建档"},
                    "conversation_thread_id": "t0",
                    "created_at": datetime.fromisoformat(f"{old_reval_str}T12:00:00+00:00"),
                },
                {
                    "workspace_id": "ws-sv-inc",
                    "verdict_id": "VER-3",
                    "verdict_at": datetime.fromisoformat(f"{today_str}T11:00:00+00:00"),
                    "word": "NO_CHANGE",
                    "trigger_kind": "agenda",
                    "trigger_ref": "s2",
                    "progress": "some",
                    "next_due": None,
                    "payload": {"summary": "更新情景赔率卡"},
                    "conversation_thread_id": "t2",
                    "created_at": datetime.fromisoformat(f"{today_str}T11:00:00+00:00"),
                },
                # Same-day multiple verdicts on GOOGL: returned in reverse order
                # (09:00 first, 16:00 second) to verify full-timestamp sorting
                {
                    "workspace_id": "ws-same-day",
                    "verdict_id": "VER-MORN",
                    "verdict_at": datetime.fromisoformat(f"{today_str}T09:00:00+00:00"),
                    "word": "THESIS_STRENGTHENED",
                    "trigger_kind": "earnings",
                    "trigger_ref": "q3",
                    "progress": "resolved",
                    "next_due": None,
                    "payload": {"summary": "早盘季报上调论点"},
                    "conversation_thread_id": "t-morning",
                    "created_at": datetime.fromisoformat(f"{today_str}T09:00:00+00:00"),
                },
                {
                    "workspace_id": "ws-same-day",
                    "verdict_id": "VER-AFT",
                    "verdict_at": datetime.fromisoformat(f"{today_str}T16:00:00+00:00"),
                    "word": "NO_CHANGE",
                    "trigger_kind": "price_move",
                    "trigger_ref": "pm1",
                    "progress": "none",
                    "next_due": None,
                    "payload": {"summary": "收盘扫描无变化"},
                    "conversation_thread_id": "t-afternoon",
                    "created_at": datetime.fromisoformat(f"{today_str}T16:00:00+00:00"),
                },
                {
                    "workspace_id": "ws-first-only",
                    "verdict_id": "VER-AMZN-1",
                    "verdict_at": datetime.fromisoformat(f"{old_reval_str}T12:00:00+00:00"),
                    "word": "NEW_THESIS",
                    "trigger_kind": "initial",
                    "trigger_ref": "init",
                    "progress": "resolved",
                    "next_due": None,
                    "payload": {"summary": "初始建档"},
                    "conversation_thread_id": "t-amzn-0",
                    "created_at": datetime.fromisoformat(f"{old_reval_str}T12:00:00+00:00"),
                },
            ]
        return []

    cur.fetchall.side_effect = _fetchall
    conn = create_autospec(AsyncConnection, instance=True)
    conn.__aenter__.return_value = conn
    conn.__aexit__.return_value = None
    conn.cursor.return_value = cur

    mock_budget = create_autospec(board_mod.get_budget_today)
    mock_budget.return_value = {
        "cap_usd": 50.0,
        "spent_usd": 0.0,
        "open_reserved_usd": 0.0,
    }
    monkeypatch.setattr(board_mod, "get_budget_today", mock_budget)
    monkeypatch.setattr(board_mod, "get_db_connection", lambda: conn)
    mock_coverage = create_autospec(board_mod.get_user_coverage)
    mock_coverage.return_value = {}
    monkeypatch.setattr(board_mod, "get_user_coverage", mock_coverage)

    board = await board_mod.build_coverage_board(user_id="u1")
    by_ticker = {c["ticker"]: c for c in board["companies"]}

    # Round 3 #3: window query filters by workspace_id = ANY(%s) and casts to bigint
    lag_queries = [(s, p) for s, p in executed_queries if "LAG(" in s]
    assert len(lag_queries) == 1
    assert "WHERE workspace_id = ANY(%s)" in lag_queries[0][0]
    assert "::bigint" in lag_queries[0][0]
    assert lag_queries[0][1] == (
        ["ws-no-change", "ws-sv-inc", "ws-same-day", "ws-first-only"],
    )

    meta = by_ticker["META"]
    assert "last_research_at" not in meta
    assert meta["last_scan_at"] == f"{today_str}T12:00:00+00:00"
    assert meta["last_revaluation_at"] == f"{old_reval_str}T12:00:00+00:00"
    assert meta["scan_staleness"] == 1.0
    assert meta["revaluation_staleness"] > meta["scan_staleness"]
    assert meta["scan_only_stale"] is True

    nvda = by_ticker["NVDA"]
    assert "last_research_at" not in nvda
    assert nvda["last_scan_at"] == f"{today_str}T11:00:00+00:00"
    assert nvda["last_revaluation_at"] == f"{today_str}T11:00:00+00:00"
    assert nvda["scan_staleness"] == 1.0
    assert nvda["revaluation_staleness"] == 1.0
    assert nvda["scan_only_stale"] is False

    # Item 2: same-day 09:00 THESIS_STRENGTHENED and 16:00 NO_CHANGE on GOOGL
    googl = by_ticker["GOOGL"]
    assert googl["last_scan_at"] == f"{today_str}T16:00:00+00:00"
    assert googl["last_revaluation_at"] == f"{today_str}T09:00:00+00:00"
    assert googl["last_verdict"]["word"] == "NO_CHANGE"
    assert googl["last_verdict"]["summary"] == "收盘扫描无变化"
    assert googl["last_verdict"]["thread_id"] == "t-afternoon"

    # Item 8: first historical version on AMZN (version_no=1, scenario_version=3)
    # does NOT count as a scenario_version increment
    amzn = by_ticker["AMZN"]
    assert amzn["last_revaluation_at"] == f"{old_reval_str}T12:00:00+00:00"

    # Q-002 on META had empty why/decision_impact so it must NOT be scheduled
    cand_tasks = [c["task"] for c in board["candidates"]]
    assert any("Q-001" in t and "Reels" in t for t in cand_tasks)
    assert not any("Q-002" in t for t in cand_tasks)
    for cand in board["candidates"]:
        assert cand.get("decision_impact")
        assert "解决后改变的决定=" in cand.get("why", "")

    # dalton_record_plan refuses a dispatch whose decision_impact is '无' OR
    # when both decision_impact and why are omitted (Item 6)
    monkeypatch.setattr(
        dt_mod,
        "verify_workspace_access",
        create_autospec(dt_mod.verify_workspace_access, return_value=None),
    )
    monkeypatch.setattr(
        dt_mod,
        "build_coverage_board",
        create_autospec(dt_mod.build_coverage_board, return_value=board),
    )
    monkeypatch.setattr(
        plans_db,
        "upsert_daily_plan",
        create_autospec(
            plans_db.upsert_daily_plan, return_value={"created_at": today_str}
        ),
    )
    tools = {t.name: t for t in dt_mod.build_director_tools(role="chief_of_staff")}
    refused_raw = await tools["dalton_record_plan"].ainvoke(
        {
            "dispatches": [
                {
                    "ticker": "META",
                    "workspace_id": "ws-no-change",
                    "task": "无决定影响任务",
                    "kind": "open_question",
                    "est_usd": 1.0,
                    "decision_impact": "无",
                }
            ]
        },
        config={"configurable": {"user_id": "u1"}},
    )
    refused = json.loads(refused_raw)
    assert refused["ok"] is False
    assert refused["error"] == "missing_decision_impact"

    refused_omitted_raw = await tools["dalton_record_plan"].ainvoke(
        {
            "dispatches": [
                {
                    "ticker": "META",
                    "workspace_id": "ws-no-change",
                    "task": "完全省略决定影响字段的任务",
                    "kind": "open_question",
                    "est_usd": 1.0,
                }
            ]
        },
        config={"configurable": {"user_id": "u1"}},
    )
    refused_omitted = json.loads(refused_omitted_raw)
    assert refused_omitted["ok"] is False
    assert refused_omitted["error"] == "missing_decision_impact"

    # Round 3 #4: empty/null decision_impact falls back to valid why; placeholder
    # markers ("null", "na", "n/a", "无。", "暂无", "none") with trailing punctuation/spaces are rejected
    for empty_di in (None, "", "   ", "null", "NULL。"):
        fallback_ok_raw = await tools["dalton_record_plan"].ainvoke(
            {
                "dispatches": [
                    {
                        "ticker": "META",
                        "workspace_id": "ws-no-change",
                        "task": "回退到有效 why 的任务",
                        "kind": "open_question",
                        "est_usd": 1.0,
                        "decision_impact": empty_di,
                        "why": "决定是否将可执行度上调为 actionable",
                    }
                ]
            },
            config={"configurable": {"user_id": "u1"}},
        )
        fallback_ok = json.loads(fallback_ok_raw)
        assert fallback_ok["ok"] is True, empty_di

    for bad_marker in ("null", "na", "n/a", "无。", "暂无", "none", "  暂无！ "):
        bad_raw = await tools["dalton_record_plan"].ainvoke(
            {
                "dispatches": [
                    {
                        "ticker": "META",
                        "workspace_id": "ws-no-change",
                        "task": "空话决定影响任务",
                        "kind": "open_question",
                        "est_usd": 1.0,
                        "decision_impact": bad_marker,
                    }
                ]
            },
            config={"configurable": {"user_id": "u1"}},
        )
        bad_res = json.loads(bad_raw)
        assert bad_res["ok"] is False, bad_marker
        assert bad_res["error"] == "missing_decision_impact", bad_marker

    # Round 3 #3: when user has no workspaces, the LAG window query is skipped
    executed_queries.clear()
    cur.fetchall.side_effect = lambda: []
    await board_mod.build_coverage_board(user_id="u-empty")
    assert not any("LAG(" in s for s, _ in executed_queries)


@pytest.mark.asyncio
async def test_b5b_weekly_review_first_of_month_archive_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Batch 5b #2a (and Round 2 #4, #5):
    - Whether a weekly review is the first issue of the month is determined by
      whether any completed weekly draft exists earlier in `end`'s month (so if
      November's first weekly review runs on 2026-11-13, it still requires
      dalton/drafts/2026-10-monthly-review.md; if 2026-11-06-weekly.md exists,
      2026-11-13 is the second issue and does not require the archive).
    - Only the previous month's archive file (<prev_month>-monthly-review.md)
      satisfies the check; having only <end_month>-monthly-review.md is rejected.
    """
    _patch_knowledge(monkeypatch, [])
    end_date = "2026-11-06"
    push_path = f"research/push/{end_date}-director-weekly.md"
    push_text = "## 周度复盘推送\n本周核心结论。\n"
    base_files = {
        f"dalton/research/weekly-{end_date}/screen.json": json.dumps(
            {"core": [{"ticker": "META", "workspace": "Meta Platforms"}], "flagged": []}
        ),
        f"dalton/research/weekly-{end_date}/attribution.json": json.dumps(
            {"META": {"eps_chg": 0.02, "mult_chg": -0.01}, "rows": ["x" * 60]}
        ),
        f"dalton/research/weekly-{end_date}/core-META.md": "# META 周度深挖\n" + "内容" * 80,
        f"dalton/drafts/{end_date}-weekly.md": "# 周会稿\n" + "正文" * 300,
        push_path: push_text,
        f"{push_path}.language.json": _language_json(push_text),
    }
    params = {
        "home_dir": "dalton",
        "end": end_date,
        "coverage_path": "dalton/coverage.yaml",
    }

    # 1. Omitted monthly review archive -> rejected
    res_missing = await run_check_done(
        workflow="weekly-coverage-review",
        params=params,
        backend=_make_backend(base_files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert res_missing["done"] is False
    assert any(
        "2026-10-monthly-review.md" in m for m in res_missing["missing"]
    ), res_missing["missing"]

    # 2. Empty monthly review archive -> rejected
    res_empty = await run_check_done(
        workflow="weekly-coverage-review",
        params=params,
        backend=_make_backend(
            {**base_files, "dalton/drafts/2026-10-monthly-review.md": "   \n"}
        ),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert res_empty["done"] is False
    assert any(
        "2026-10-monthly-review.md" in m for m in res_empty["missing"]
    ), res_empty["missing"]

    # 3. Item 5 & Round 3 #1, #2: Only current month's archive (2026-11-monthly-review.md)
    # exists, missing previous month's archive (2026-10-monthly-review.md) -> rejected,
    # even if caller passes prev_month="2026-11", monthly_review_draft="dalton/drafts/2026-11-monthly-review.md",
    # or first_of_month=False.
    wrong_month_files = {
        **base_files,
        "dalton/drafts/2026-11-monthly-review.md": "# 2026-11 月度复盘\n错写成当月文件名。\n",
    }
    for override_params in (
        params,
        {**params, "prev_month": "2026-11"},
        {
            **params,
            "monthly_review_draft": "dalton/drafts/2026-11-monthly-review.md",
        },
        {**params, "first_of_month": False},
    ):
        res_wrong_month = await run_check_done(
            workflow="weekly-coverage-review",
            params=override_params,
            backend=_make_backend(wrong_month_files),
            workspace_id=WS,
            thread_id="short-1",
        )
        assert res_wrong_month["done"] is False, override_params
        assert any(
            "2026-10-monthly-review.md" in m for m in res_wrong_month["missing"]
        ), (override_params, res_wrong_month["missing"])

    # 4. Non-empty previous-month monthly review archive present -> passes
    res_ok = await run_check_done(
        workflow="weekly-coverage-review",
        params=params,
        backend=_make_backend(
            {
                **base_files,
                "dalton/drafts/2026-10-monthly-review.md": "# 2026-10 月度复盘\n情景覆盖率 92%，漏提醒 0 次。\n",
            }
        ),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert res_ok["done"] is True, res_ok["missing"]

    # 5. Item 4: First weekly review of November running on Nov 13 (no earlier
    # 2026-11-*-weekly.md) still requires 2026-10-monthly-review.md; when
    # 2026-11-06-weekly.md exists (second issue of the month), it does not.
    end_nov13 = "2026-11-13"
    push_nov13 = f"research/push/{end_nov13}-director-weekly.md"
    files_nov13 = {
        f"dalton/research/weekly-{end_nov13}/screen.json": json.dumps(
            {"core": [{"ticker": "META", "workspace": "Meta Platforms"}], "flagged": []}
        ),
        f"dalton/research/weekly-{end_nov13}/attribution.json": json.dumps(
            {"META": {"eps_chg": 0.02, "mult_chg": -0.01}, "rows": ["x" * 60]}
        ),
        f"dalton/research/weekly-{end_nov13}/core-META.md": "# META 周度深挖\n" + "内容" * 80,
        f"dalton/drafts/{end_nov13}-weekly.md": "# 周会稿\n" + "正文" * 300,
        push_nov13: push_text,
        f"{push_nov13}.language.json": _language_json(push_text),
    }
    params_nov13 = {
        "home_dir": "dalton",
        "end": end_nov13,
        "coverage_path": "dalton/coverage.yaml",
    }
    res_nov13_first_missing = await run_check_done(
        workflow="weekly-coverage-review",
        params=params_nov13,
        backend=_make_backend(files_nov13),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert res_nov13_first_missing["done"] is False
    assert any(
        "2026-10-monthly-review.md" in m for m in res_nov13_first_missing["missing"]
    ), res_nov13_first_missing["missing"]

    res_nov13_second_issue = await run_check_done(
        workflow="weekly-coverage-review",
        params=params_nov13,
        backend=_make_backend(
            {
                **files_nov13,
                "dalton/drafts/2026-11-06-weekly.md": "# 上周周会稿\n" + "正文" * 300,
            }
        ),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert res_nov13_second_issue["done"] is True, res_nov13_second_issue["missing"]


@pytest.mark.asyncio
async def test_b5b_sector_delta_increment_and_period_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Batch 5b #2b: dalton-sector-delta requires the increment file to exist,
    be non-empty, and state the covered period (since -> until).
    """
    _patch_knowledge(monkeypatch, ["thesis"])
    _patch_verdicts(monkeypatch, [_verdict_row("THESIS_STRENGTHENED", "internal_material")])

    last_run_ok = json.dumps(
        {
            "subject_kind": "sector",
            "sector": "AI 基础设施",
            "unit_id": "u-1",
            "since": "2026-10-16",
            "until": "2026-10-23",
            "window_advanced": True,
            "committed_at": "2026-10-23T11:00:00+08:00",
            "run_id": "20261023-1100",
            "material": "yes",
            "summary": "云厂商上修 CapEx 指引",
        },
        ensure_ascii=False,
    )
    base_files = {
        "research/tracker/last_run.json": last_run_ok,
        "research/tracker/updates.log": "2026-10-23T11:00:00 | 20261023-1100 | material=yes | 云厂商上修\n",
    }

    # 1. Missing increment note -> rejected
    res_missing = await run_check_done(
        workflow="dalton-sector-delta",
        params={"as_of": "2026-10-23"},
        backend=_make_backend(base_files),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert res_missing["done"] is False
    assert any("2026-10-23-delta.md" in m for m in res_missing["missing"]), res_missing["missing"]

    # 2. Increment note exists and is non-empty, but omits covered period -> rejected
    res_no_period = await run_check_done(
        workflow="dalton-sector-delta",
        params={"as_of": "2026-10-23"},
        backend=_make_backend(
            {
                **base_files,
                "research/2026-10-23-delta.md": "# 行业增量笔记\n" + "本轮发现云厂商上修资本开支指引。" * 15,
            }
        ),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert res_no_period["done"] is False
    assert any("未写明本轮覆盖的期间" in m for m in res_no_period["missing"]), res_no_period["missing"]

    # 3. Increment note exists, is non-empty, and states covered period -> passes
    res_ok = await run_check_done(
        workflow="dalton-sector-delta",
        params={"as_of": "2026-10-23"},
        backend=_make_backend(
            {
                **base_files,
                "research/2026-10-23-delta.md": (
                    "# 行业增量笔记（覆盖期间：2026-10-16 至 2026-10-23）\n"
                    + "本轮发现云厂商上修资本开支指引，已更新行业支柱 P1。" * 10
                ),
            }
        ),
        workspace_id=WS,
        thread_id="short-1",
    )
    assert res_ok["done"] is True, res_ok["missing"]


@pytest.mark.asyncio
async def test_b5b_earnings_calendar_scan_persisted_and_dates_confirmed_or_pending_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Batch 5b #2c: dalton-earnings-calendar requires the scan JSONL file to be
    persisted on disk and every date to be either confirmed or marked 待确认.
    """
    _patch_knowledge(monkeypatch, [])
    _patch_calendar_signal(monkeypatch, status="resolved")
    _patch_home_workspace(monkeypatch)
    _patch_calendar_mirror(monkeypatch, _cal_ledger())

    # 1. Scan file missing -> rejected
    files_no_scan = _cal_files()
    files_no_scan.pop("dalton/research/earnings-scan-2026-10-23.jsonl", None)
    res_missing_scan = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=CAL_PARAMS,
        backend=_make_backend(files_no_scan),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
    )
    assert res_missing_scan["done"] is False
    assert any(
        "earnings-scan-2026-10-23.jsonl" in m for m in res_missing_scan["missing"]
    ), res_missing_scan["missing"]

    # 2. Scan file has a date that is neither confirmed nor marked 待确认 -> rejected
    bad_scan_line = (
        json.dumps(
            {
                "ticker": "GOOGL",
                "name": "Alphabet",
                "status": "pending",
                "earnings_date": "2026-11-05",
                "confidence": "high",
                "notes": "FMP 日期但未标待确认",
            },
            ensure_ascii=False,
        )
        + "\n"
    )
    res_unmarked = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=CAL_PARAMS,
        backend=_make_backend(
            _cal_files(**{"dalton/research/earnings-scan-2026-10-23.jsonl": bad_scan_line})
        ),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
    )
    assert res_unmarked["done"] is False
    assert any(
        "未标明确认或待确认" in m for m in res_unmarked["missing"]
    ), res_unmarked["missing"]

    # 3. Scan file persisted and every date is confirmed or marked 待确认 -> passes
    res_ok = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=CAL_PARAMS,
        backend=_make_backend(_cal_files()),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
    )
    assert res_ok["done"] is True, res_ok["missing"]

    # 4. Item 1: already_reported rows (this quarter already reported, next
    # quarter unannounced — with or without date) in scan JSONL -> passes
    already_reported_scan = (
        "\n".join(
            [
                json.dumps(
                    {
                        "ticker": "META",
                        "name": "Meta Platforms",
                        "status": "confirmed",
                        "earnings_date": "2026-10-30",
                        "fiscal_quarter": "Q3 2026",
                        "time_of_day": "AMC",
                        "confidence": "high",
                        "official_source": "https://investor.atmeta.com/pr",
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "ticker": "TSMC",
                        "name": "Taiwan Semiconductor",
                        "status": "already_reported",
                        "earnings_date": "2026-10-15",
                        "fiscal_quarter": "Q3 2026",
                        "notes": "本季已于 10-15 发布，下季日期尚未公布",
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "ticker": "ASML",
                        "name": "ASML Holding",
                        "status": "already_reported",
                        "earnings_date": "",
                        "fiscal_quarter": "Q3 2026",
                        "notes": "本季已发布，下季未公布",
                    },
                    ensure_ascii=False,
                ),
            ]
        )
        + "\n"
    )
    res_already_reported = await run_check_done(
        workflow="dalton-earnings-calendar",
        params=CAL_PARAMS,
        backend=_make_backend(
            _cal_files(
                **{"dalton/research/earnings-scan-2026-10-23.jsonl": already_reported_scan}
            )
        ),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
    )
    assert res_already_reported["done"] is True, res_already_reported["missing"]


@pytest.mark.asyncio
async def test_earnings_calendar_zero_eligible_list_roll_diff_and_check_done(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When 0 companies are eligible (e.g. Radar-only roster with Radar calendar off),
    list -> roll -> diff -> publish/close -> dalton_check_done succeeds end-to-end."""
    import importlib.util
    import sys

    import yaml

    repo_root = Path(__file__).resolve().parents[3]
    script_path = (
        repo_root
        / "plugins"
        / "dalton"
        / "skills"
        / "dalton-earnings-calendar"
        / "scripts"
        / "calendar_state.py"
    )
    spec = importlib.util.spec_from_file_location("calendar_state_zero_eligible", script_path)
    assert spec is not None and spec.loader is not None
    cal = importlib.util.module_from_spec(spec)
    sys.modules["calendar_state_zero_eligible"] = cal
    spec.loader.exec_module(cal)

    as_of = "2026-10-23"
    dalton_dir = tmp_path / "dalton"
    dalton_dir.mkdir(parents=True, exist_ok=True)
    cov_file = dalton_dir / "coverage.yaml"
    state_file = dalton_dir / "earnings-calendar.json"

    cov_file.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "tier_policies": {
                    "core": {"earnings_calendar": True, "earnings_stages": ["tm3", "t0", "tp1"]},
                    "watch": {"earnings_calendar": True, "earnings_stages": ["t0"]},
                    "radar": {"earnings_calendar": False, "earnings_stages": []},
                },
                "companies": [
                    {
                        "ticker": "NET",
                        "name": "Cloudflare",
                        "tier": "radar",
                        "market": "US",
                        "workspace": {"name": "NET", "status": "none"},
                        "earnings": {"group": "C"},
                    }
                ],
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    # Pre-seed an existing Radar entry so weekly roll must prune it before publish.
    state_file.write_text(
        json.dumps(
            {
                "updated": "2026-10-16",
                "entries": {
                    "NET": {
                        "name": "Cloudflare",
                        "tier": "Radar",
                        "workspace_id": None,
                        "status": "confirmed",
                        "date_status": "confirmed",
                        "quarter": "FY26Q3",
                        "date": "2026-11-05",
                        "automations": {},
                    }
                },
                "reported": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 1. list returns 0 eligible companies and writes a valid empty scan JSONL file.
    rc_list = cal.main(
        [
            "--coverage",
            str(cov_file),
            "--state",
            str(state_file),
            "--json",
            "list",
            "--today",
            as_of,
        ]
    )
    assert rc_list == 0
    list_out = json.loads(capsys.readouterr().out)
    assert list_out["counts"]["total"] == 0
    assert list_out["companies"] == []
    scan_file = Path(list_out["empty_scan_file"])
    assert scan_file == dalton_dir / "research" / f"earnings-scan-{as_of}.jsonl"
    assert scan_file.is_file()
    scan_text = scan_file.read_text(encoding="utf-8")
    scan_row = json.loads(scan_text.strip())
    assert scan_row["status"] == "empty_scan"
    assert scan_row["eligible_count"] == 0
    assert scan_row["as_of"] == as_of

    # 2. roll prunes disabled Radar entry, leaving a clean empty entries ledger.
    rc_roll = cal.main(
        [
            "--coverage",
            str(cov_file),
            "--state",
            str(state_file),
            "--json",
            "roll",
            "--today",
            as_of,
        ]
    )
    assert rc_roll == 0
    roll_out = json.loads(capsys.readouterr().out)
    assert roll_out["pruned_count"] == 1
    assert roll_out["pruned"][0]["ticker"] == "NET"
    cleaned_ledger_text = state_file.read_text(encoding="utf-8")
    cleaned_ledger = json.loads(cleaned_ledger_text)
    assert cleaned_ledger["entries"] == {}

    # 3. diff reconciles the empty scan file cleanly with exit code 0.
    rc_diff = cal.main(
        [
            "--coverage",
            str(cov_file),
            "--state",
            str(state_file),
            "--json",
            "diff",
            "--scan",
            str(scan_file),
        ]
    )
    assert rc_diff == 0
    diff_out = json.loads(capsys.readouterr().out)
    assert diff_out["ok"] is True
    assert diff_out["reconciled"] is True
    assert diff_out["empty_scan"] is True
    assert diff_out["total_parsed_records"] == 0
    assert diff_out["bad_lines"] == []
    assert diff_out["missing"] == []

    # 4. dalton_check_done accepts the 0-company scan + cleaned mirror + resolved signal.
    _patch_knowledge(monkeypatch, [])
    _patch_calendar_signal(monkeypatch, status="resolved")
    _patch_home_workspace(monkeypatch)
    _patch_calendar_mirror(monkeypatch, cleaned_ledger)

    push_text = (
        "# 财报日历周报（2026-10-23）\n\n"
        "## 结论\n\n"
        "本轮符合财报日历条件的覆盖公司为 0 家，已清理已关闭分档条目并发布更新后的台账镜像。\n\n"
        "## 要点\n\n"
        "1. 本轮覆盖名单中仅有已关闭财报日历的分档公司，台账已清空并同步。\n\n"
        "## 来源\n\n"
        "- 本地台账 `Home/dalton/earnings-calendar.json` 与 `coverage.yaml`。\n"
    )
    zero_files = {
        f"dalton/research/earnings-scan-{as_of}.jsonl": scan_text,
        CAL_LEDGER_PATH: cleaned_ledger_text,
        CAL_PUSH: push_text,
        f"{CAL_PUSH}.language.json": _language_json(push_text),
    }
    res_ok = await run_check_done(
        workflow="dalton-earnings-calendar",
        params={"as_of": as_of},
        backend=_make_backend(zero_files),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
    )
    assert res_ok["done"] is True, res_ok["missing"]

    # 5. Negative checks: 0-byte empty file and malformed empty_scan rows stay rejected.
    res_zero_bytes = await run_check_done(
        workflow="dalton-earnings-calendar",
        params={"as_of": as_of},
        backend=_make_backend(
            {**zero_files, f"dalton/research/earnings-scan-{as_of}.jsonl": ""}
        ),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
    )
    assert res_zero_bytes["done"] is False

    spoofed_scan = json.dumps(
        {"ticker": "META", "status": "empty_scan", "earnings_date": "2026-10-30"},
        ensure_ascii=False,
    ) + "\n"
    res_spoofed = await run_check_done(
        workflow="dalton-earnings-calendar",
        params={"as_of": as_of},
        backend=_make_backend(
            {**zero_files, f"dalton/research/earnings-scan-{as_of}.jsonl": spoofed_scan}
        ),
        workspace_id=None,
        user_id="user-1",
        thread_id="short-1",
    )
    assert res_spoofed["done"] is False

    # 6. Filtered list (--tier radar) returning 0 does not write an empty scan file.
    filtered_dir = tmp_path / "filtered_case"
    filtered_dir.mkdir(parents=True, exist_ok=True)
    filtered_state = filtered_dir / "earnings-calendar.json"
    rc_filtered = cal.main(
        [
            "--coverage",
            str(cov_file),
            "--state",
            str(filtered_state),
            "--json",
            "list",
            "--tier",
            "radar",
            "--today",
            as_of,
        ]
    )
    assert rc_filtered == 0
    filtered_out = json.loads(capsys.readouterr().out)
    assert "empty_scan_file" not in filtered_out
    assert not (filtered_dir / "research" / f"earnings-scan-{as_of}.jsonl").exists()


def test_calendar_state_list_missing_or_unreadable_coverage_fails_without_writing_empty_scan(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When coverage.yaml is missing or unreadable, `calendar_state.py list` exits non-zero
    and must NOT write an empty scan JSONL file."""
    import importlib.util
    import sys

    repo_root = Path(__file__).resolve().parents[3]
    script_path = (
        repo_root
        / "plugins"
        / "dalton"
        / "skills"
        / "dalton-earnings-calendar"
        / "scripts"
        / "calendar_state.py"
    )
    spec = importlib.util.spec_from_file_location("calendar_state_r8_missing_cov", script_path)
    assert spec is not None and spec.loader is not None
    cal = importlib.util.module_from_spec(spec)
    sys.modules["calendar_state_r8_missing_cov"] = cal
    spec.loader.exec_module(cal)

    as_of = "2026-10-23"

    # 1. Explicit --coverage points to a missing file.
    case1_dir = tmp_path / "explicit_missing"
    case1_dir.mkdir(parents=True, exist_ok=True)
    rc1 = cal.main(
        [
            "--coverage",
            str(case1_dir / "does-not-exist.yaml"),
            "--state",
            str(case1_dir / "earnings-calendar.json"),
            "--json",
            "list",
            "--today",
            as_of,
        ]
    )
    assert rc1 != 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["ok"] is False
    assert not (case1_dir / "research" / f"earnings-scan-{as_of}.jsonl").exists()

    # 2. No --coverage and no default coverage.yaml in cwd or env.
    case2_dir = tmp_path / "implicit_missing"
    case2_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("DALTON_COVERAGE_PATH", raising=False)
    monkeypatch.chdir(case2_dir)
    rc2 = cal.main(
        [
            "--state",
            str(case2_dir / "earnings-calendar.json"),
            "--json",
            "list",
            "--today",
            as_of,
        ]
    )
    assert rc2 != 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["ok"] is False
    assert not (case2_dir / "research" / f"earnings-scan-{as_of}.jsonl").exists()

    # 3. Unparseable / corrupt coverage.yaml must also fail without writing empty_scan.
    case3_dir = tmp_path / "corrupt_cov"
    case3_dir.mkdir(parents=True, exist_ok=True)
    corrupt_cov = case3_dir / "coverage.yaml"
    corrupt_cov.write_text("companies: [unclosed\n", encoding="utf-8")
    rc3 = cal.main(
        [
            "--coverage",
            str(corrupt_cov),
            "--state",
            str(case3_dir / "earnings-calendar.json"),
            "--json",
            "list",
            "--today",
            as_of,
        ]
    )
    assert rc3 != 0
    out3 = json.loads(capsys.readouterr().out)
    assert out3["ok"] is False
    assert not (case3_dir / "research" / f"earnings-scan-{as_of}.jsonl").exists()


def test_calendar_state_diff_rejects_empty_scan_when_tier_switch_re_enabled(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """After an empty_scan file is generated with Radar off, enabling Radar makes eligible_count > 0
    and `calendar_state.py diff` must return 1 (missing scan) instead of reconciling."""
    import importlib.util
    import sys

    import yaml

    repo_root = Path(__file__).resolve().parents[3]
    script_path = (
        repo_root
        / "plugins"
        / "dalton"
        / "skills"
        / "dalton-earnings-calendar"
        / "scripts"
        / "calendar_state.py"
    )
    spec = importlib.util.spec_from_file_location("calendar_state_r8_diff_empty", script_path)
    assert spec is not None and spec.loader is not None
    cal = importlib.util.module_from_spec(spec)
    sys.modules["calendar_state_r8_diff_empty"] = cal
    spec.loader.exec_module(cal)

    as_of = "2026-10-23"
    dalton_dir = tmp_path / "dalton"
    dalton_dir.mkdir(parents=True, exist_ok=True)
    cov_file = dalton_dir / "coverage.yaml"
    state_file = dalton_dir / "earnings-calendar.json"

    def _write_cov(*, radar_enabled: bool) -> None:
        cov_file.write_text(
            yaml.safe_dump(
                {
                    "schema_version": 1,
                    "tier_policies": {
                        "core": {"earnings_calendar": True, "earnings_stages": ["tm3", "t0", "tp1"]},
                        "watch": {"earnings_calendar": True, "earnings_stages": ["t0"]},
                        "radar": {"earnings_calendar": radar_enabled, "earnings_stages": []},
                    },
                    "companies": [
                        {
                            "ticker": "NET",
                            "name": "Cloudflare",
                            "tier": "radar",
                            "market": "US",
                            "workspace": {"name": "NET", "status": "none"},
                            "earnings": {"group": "C"},
                        }
                    ],
                },
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )

    _write_cov(radar_enabled=False)

    # Generate empty_scan while 0 companies are eligible.
    rc_list = cal.main(
        [
            "--coverage",
            str(cov_file),
            "--state",
            str(state_file),
            "--json",
            "list",
            "--today",
            as_of,
        ]
    )
    assert rc_list == 0
    list_out = json.loads(capsys.readouterr().out)
    scan_file = Path(list_out["empty_scan_file"])
    assert scan_file.is_file()

    # With Radar still off, diff accepts the empty_scan file.
    rc_diff_ok = cal.main(
        [
            "--coverage",
            str(cov_file),
            "--state",
            str(state_file),
            "--json",
            "diff",
            "--scan",
            str(scan_file),
        ]
    )
    assert rc_diff_ok == 0
    diff_ok_out = json.loads(capsys.readouterr().out)
    assert diff_ok_out["ok"] is True
    assert diff_ok_out["empty_scan"] is True

    # Turn Radar earnings_calendar switch ON -> NET is now eligible -> diff must return 1.
    _write_cov(radar_enabled=True)
    rc_diff_stale = cal.main(
        [
            "--coverage",
            str(cov_file),
            "--state",
            str(state_file),
            "--json",
            "diff",
            "--scan",
            str(scan_file),
        ]
    )
    assert rc_diff_stale == 1
    diff_stale_out = json.loads(capsys.readouterr().out)
    assert diff_stale_out["ok"] is False
    assert diff_stale_out["reconciled"] is False
    assert diff_stale_out["empty_scan"] is False
    assert diff_stale_out["eligible_count"] == 1
    assert diff_stale_out["eligible_tickers"] == ["NET"]


@pytest.mark.asyncio
async def test_p0b_r3_deep_update_args_json_missing_corrupt_or_unreadable_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 #1: Once an earnings-deep-update run is located (status.json + journals present),
    a missing, corrupt, or unreadable args.json MUST fail check_done rather than falling
    back to caller params (omitting model_path); and status, journals, and args.json
    resolve from the exact same run directory (even when thread_id is omitted)."""
    _patch_knowledge(monkeypatch, ["thesis", "debate", "drivers", "management"])
    _patch_verdicts(monkeypatch, [_verdict_row("NO_CHANGE", trigger_kind="earnings")])

    r_rel = "research/2026-10-28-deep-FY26Q3"
    run_dir = ".agents/threads/short-de/workflows/run-deep-r3"
    draft_path = "drafts/2026-10-28-deep-FY26Q3.md"
    draft_text = "# META 深度点评\n" + ("正文内容" * 200)
    params_no_model = {
        "ticker": "META",
        "quarter": "FY26Q3",
        "workspace_dir": ".",
        "release_date": "2026-10-28",
    }

    def _deep_files(args_text: str | None) -> dict[str, str]:
        files = _with_full_language_sidecars(
            {
                draft_path: draft_text,
                f"{r_rel}/thesis-calibration.md": "校准结论" * 40,
                f"{r_rel}/management-delta.md": "指引兑现" * 25,
                f"{r_rel}/reconcile.md": "对账说明" * 25,
                f"{r_rel}/reconcile.json": json.dumps({"wrong": 0, "partial": 0}),
                f"{r_rel}/knowledge-revision.json": json.dumps({"thesis": {"ops": []}, "pad": "x" * 40}),
                f"{run_dir}/status.json": json.dumps(
                    {"run_id": "run-deep-r3", "name": "earnings-deep-update", "status": "completed", "updated_at": 100.0}
                ),
                f"{run_dir}/journal/审稿.json": json.dumps(
                    {
                        "label": "审稿",
                        "dispatches": [
                            {
                                "label": "审稿",
                                "status": "ok",
                                "seq": 1,
                                "recorded_at": 50.0,
                                "draft_sha256": _draft_hash(draft_text),
                                "result": {"verdict": "pass", "summary": "ok", "items": _nine_items(), "must_fix": []},
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
            }
        )
        if args_text is not None:
            files[f"{run_dir}/args.json"] = args_text
        return files

    # (a) Missing args.json -> MUST fail (cannot skip model verification)
    res_missing = await run_check_done(
        workflow="earnings-deep-update",
        params=params_no_model,
        backend=_make_backend(_deep_files(None)),
        workspace_id=WS,
        run_id="run-deep-r3",
        thread_id="short-deep-uuid",
    )
    assert res_missing["done"] is False
    assert any("args.json" in m and "启动记录" in m for m in res_missing["missing"]), res_missing["missing"]

    # (b) Corrupt args.json -> MUST fail
    res_corrupt = await run_check_done(
        workflow="earnings-deep-update",
        params=params_no_model,
        backend=_make_backend(_deep_files("{not-valid-json")),
        workspace_id=WS,
        run_id="run-deep-r3",
        thread_id="short-deep-uuid",
    )
    assert res_corrupt["done"] is False
    assert any("args.json" in m and "损坏" in m for m in res_corrupt["missing"]), res_corrupt["missing"]

    # (c) Unreadable args.json (transport/IO error) -> MUST fail
    err_backend = _make_backend(_deep_files("{}"))
    orig_aread = err_backend.aread_text.side_effect

    async def _fail_args_read(path: str) -> str | None:
        if path.endswith("/args.json"):
            raise OSError("disk I/O error reading args.json")
        return await orig_aread(path)

    err_backend.aread_text.side_effect = _fail_args_read
    res_io = await run_check_done(
        workflow="earnings-deep-update",
        params=params_no_model,
        backend=err_backend,
        workspace_id=WS,
        run_id="run-deep-r3",
        thread_id="short-deep-uuid",
    )
    assert res_io["done"] is False
    assert any("args.json" in m and "读取失败" in m for m in res_io["missing"]), res_io["missing"]

    # (d) Same run_dir resolution when explicit run_id is passed WITHOUT thread_id:
    # status.json, journal/*.json, and args.json all resolve from the exact same run_dir!
    with_model_args = json.dumps(
        {**params_no_model, "model_path": "model/META-model-v01.xlsx"}
    )
    res_no_tid = await run_check_done(
        workflow="earnings-deep-update",
        params=params_no_model,
        backend=_make_backend(_deep_files(with_model_args)),
        workspace_id=WS,
        run_id="run-deep-r3",
        thread_id=None,
    )
    assert res_no_tid["done"] is False
    assert any("model-verification.json" in m for m in res_no_tid["missing"]), res_no_tid["missing"]
    assert any("models" in m for m in res_no_tid["missing"]), res_no_tid["missing"]

    # And missing args.json with run_id & thread_id=None ALSO fails cleanly
    res_no_tid_missing = await run_check_done(
        workflow="earnings-deep-update",
        params=params_no_model,
        backend=_make_backend(_deep_files(None)),
        workspace_id=WS,
        run_id="run-deep-r3",
        thread_id=None,
    )
    assert res_no_tid_missing["done"] is False
    assert any("args.json" in m for m in res_no_tid_missing["missing"]), res_no_tid_missing["missing"]


@pytest.mark.asyncio
async def test_p0b_r4_deep_update_args_json_empty_missing_fields_type_or_mismatch_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 #1: earnings-deep-update launch args.json MUST validate required fields,
    types, and consistency with closing params; `{}` or missing/mistyped/mismatched
    fields MUST fail check_done instead of taking the no-model branch."""
    _patch_knowledge(monkeypatch, ["thesis", "debate", "drivers", "management"])
    _patch_verdicts(monkeypatch, [_verdict_row("NO_CHANGE", trigger_kind="earnings")])
    import src.dalton.tools.check_done_tools as _cdt_mod

    monkeypatch.setattr(
        _cdt_mod,
        "_push_draft_since_epoch",
        create_autospec(_cdt_mod._push_draft_since_epoch, return_value=10),
    )

    r_rel = "research/2026-10-28-deep-FY26Q3"
    run_dir = ".agents/threads/short-de/workflows/run-deep-r4"
    draft_path = "drafts/2026-10-28-deep-FY26Q3.md"
    draft_text = "# META 深度点评\n" + ("正文内容" * 200)
    params_no_model = {
        "ticker": "META",
        "quarter": "FY26Q3",
        "workspace_dir": ".",
        "release_date": "2026-10-28",
    }

    def _make_files(args_obj: dict[str, Any]) -> dict[str, str]:
        return _with_full_language_sidecars(
            {
                draft_path: draft_text,
                "drafts/2026-10-28-deep-FY26Q3.audit.md": _sidecar_for(draft_text),
                f"{r_rel}/thesis-calibration.md": "校准结论" * 40,
                f"{r_rel}/management-delta.md": "指引兑现" * 25,
                f"{r_rel}/reconcile.md": "对账说明" * 25,
                f"{r_rel}/reconcile.json": json.dumps({"wrong": 0, "partial": 0}),
                f"{r_rel}/knowledge-revision.json": json.dumps({"thesis": {"ops": []}, "pad": "x" * 40}),
                "research/push/2026-10-28-earnings-deep-FY26Q3.md": "推送稿" * 40,
                f"{run_dir}/status.json": json.dumps(
                    {
                        "run_id": "run-deep-r4",
                        "name": "earnings-deep-update",
                        "status": "completed",
                        "started_at": 10.0,
                        "updated_at": 100.0,
                    }
                ),
                f"{run_dir}/args.json": json.dumps(args_obj),
                f"{run_dir}/journal/审稿.json": json.dumps(
                    {
                        "label": "审稿",
                        "dispatches": [
                            {
                                "label": "审稿",
                                "status": "ok",
                                "seq": 1,
                                "recorded_at": 50.0,
                                "draft_sha256": _draft_hash(draft_text),
                                "result": {"verdict": "pass", "summary": "ok", "items": _nine_items(), "must_fix": []},
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
            }
        )

    async def _check(args_obj: dict[str, Any]) -> dict[str, Any]:
        return await run_check_done(
            workflow="earnings-deep-update",
            params=params_no_model,
            backend=_make_backend(_make_files(args_obj)),
            workspace_id=WS,
            run_id="run-deep-r4",
            thread_id="short-deep-uuid",
        )

    # 1. Empty JSON object `{}` MUST fail (previously skipped model_verification & models doc!)
    res_empty = await _check({})
    assert res_empty["done"] is False
    assert any("args.json" in m and "必填字段" in m for m in res_empty["missing"]), res_empty["missing"]

    # 2. Missing a required field (`quarter`) MUST fail
    res_missing_field = await _check({"ticker": "META", "workspace_dir": ".", "release_date": "2026-10-28"})
    assert res_missing_field["done"] is False
    assert any("quarter" in m for m in res_missing_field["missing"]), res_missing_field["missing"]

    # 3. Wrong type on required field or optional `model_path` MUST fail
    res_bad_req_type = await _check({**params_no_model, "ticker": 123})
    assert res_bad_req_type["done"] is False
    assert any("ticker" in m for m in res_bad_req_type["missing"]), res_bad_req_type["missing"]

    res_bad_mp_type = await _check({**params_no_model, "model_path": 999})
    assert res_bad_mp_type["done"] is False
    assert any("model_path" in m and "类型异常" in m for m in res_bad_mp_type["missing"]), res_bad_mp_type["missing"]

    # 4. Closing param mismatch with args.json MUST fail
    res_mismatch = await _check({**params_no_model, "quarter": "FY26Q2"})
    assert res_mismatch["done"] is False
    assert any("quarter" in m and "不一致" in m for m in res_mismatch["missing"]), res_mismatch["missing"]

    # 5. Complete, correctly typed, consistent args.json without model_path passes cleanly
    res_valid = await _check(params_no_model)
    assert res_valid["done"] is True, res_valid["missing"]


@pytest.mark.asyncio
async def test_p0b_r5_full_coverage_verify_done_enforces_prepare_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5 #4: `dalton_check_done` for `full-coverage` extracts the effective mode from
    this run's `建模准备` journal dispatch, passes `--expected-mode` to `model_check.py verify-done`,
    and rejects a tampered `mode=update` ledger (and 4-sheet workbook) on a `build` run."""
    import importlib.util
    import os
    import shutil
    import subprocess
    import sys
    import openpyxl

    scripts_src = Path(__file__).resolve().parents[3] / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"
    ws = tmp_path / "ws_fc_mode_r5"
    dst_scripts = ws / ".agents" / "skills" / "dalton-model" / "scripts"
    dst_scripts.mkdir(parents=True, exist_ok=True)
    for py_f in scripts_src.glob("*.py"):
        shutil.copy2(py_f, dst_scripts / py_f.name)

    if str(scripts_src) not in sys.path:
        sys.path.insert(0, str(scripts_src))
    spec = importlib.util.spec_from_file_location("_mchk_r5_cd", scripts_src / "model_check.py")
    assert spec and spec.loader
    mchk_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mchk_mod)

    # Create a 4-sheet update workbook (missing build-only sheets like DCF / Scenarios)
    r_rel = "research/2026-10-23-fc"
    xlsx_p = ws / "model" / "META-model-v01.xlsx"
    xlsx_p.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    wb.active.title = "README & Changelog"
    wb.active["A1"] = "v01"
    for sh in ("Facts", "Guidance vs Actual", "Street vs House", "Checks"):
        wb.create_sheet(sh)["A1"] = sh
    wb.save(xlsx_p)
    wb.close()

    # Write a ledger whose mode was tampered to "update" (so without --expected-mode it passes!)
    mchk_mod.write_fallback_ledger(
        workspace_dir=ws,
        ticker="META",
        research_dir=ws / r_rel,
        candidate_path=xlsx_p,
        kind="modeling",
        failed_stages=["check", "consensus"],
        run_id="run-fc-r5-build",
        workflow="full-coverage",
        mode="update",
    )
    ledger_text = (ws / r_rel / "model_dump" / "model-verification.json").read_text(encoding="utf-8")

    memo_text = "# 深度备忘录\n" + "核心分析内容。" * 150
    memo_sha = _draft_hash(memo_text)
    run_prefix = ".agents/threads/short-fc/workflows/run-fc-r5-build"
    base_files = {
        f"{r_rel}/facts.md": "<!-- FACTS-LEDGER\n{}\n-->\n" + "底表" * 300,
        f"{r_rel}/questions.md": "# 12 问\n" + "问题" * 150,
        f"{r_rel}/ea.md": "A" * 250 + "\n<!-- 完成 -->",
        f"{r_rel}/eb.md": "B" * 250 + "\n<!-- 完成 -->",
        f"{r_rel}/ec.md": "C" * 250 + "\n<!-- 完成 -->",
        f"{r_rel}/ed.md": "D" * 250 + "\n<!-- 完成 -->",
        f"{r_rel}/model_dump/model-verification.json": ledger_text,
        "model/META-model-v01.xlsx": "x" * 1200,
        "drafts/2026-10-23-memo.md": memo_text,
        "drafts/2026-10-23-memo.audit.md": f"# 数字核验报告\n- **草稿哈希**：`{memo_sha[:16]}…`\n",
        f"{r_rel}/knowledge-revision.json": json.dumps({"thesis": {"ops": [{"op": "set", "value": "x" * 40}]}}),
        f"{run_prefix}/status.json": json.dumps(
            {"run_id": "run-fc-r5-build", "name": "full-coverage", "status": "completed", "updated_at": 2.0}
        ),
        f"{run_prefix}/journal/建模准备.json": json.dumps(
            {
                "label": "建模准备",
                "dispatches": [
                    {
                        "label": "建模准备",
                        "status": "ok",
                        "seq": 3,
                        "recorded_at": 1.2,
                        "result": {"files": ["fp.json"], "summary": "build mode", "mode": "build"},
                    }
                ],
            },
            ensure_ascii=False,
        ),
        f"{run_prefix}/journal/独立审稿.json": json.dumps(
            {
                "label": "独立审稿",
                "dispatches": [
                    {
                        "label": "独立审稿",
                        "status": "ok",
                        "seq": 9,
                        "recorded_at": 1.9,
                        "draft_sha256": memo_sha,
                        "result": {"verdict": "pass", "summary": "ok", "items": _nine_items(), "must_fix": []},
                    }
                ],
            },
            ensure_ascii=False,
        ),
    }

    seen_verify_cmds: list[str] = []
    run_env = {**os.environ, "PATH": f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}"}
    backend = _make_backend(base_files)
    backend.workspace_dir = str(ws)
    orig_exec = backend.aexecute.side_effect

    async def _exec_real_verify_done(command: str, *, timeout: int | None = None) -> Any:
        if "model_check.py verify-done" in command:
            seen_verify_cmds.append(command)
            proc = subprocess.run(
                ["bash", "-c", command.replace("python3 ", f"{sys.executable} ")],
                cwd=ws,
                env=run_env,
                capture_output=True,
                text=True,
                check=False,
            )

            class _Resp:
                def __init__(self, out: str, rc: int) -> None:
                    self.output = out
                    self.exit_code = rc

            return _Resp(proc.stdout + proc.stderr, proc.returncode)
        return await orig_exec(command, timeout=timeout)

    backend.aexecute.side_effect = _exec_real_verify_done
    _patch_knowledge(monkeypatch, ["company", "thesis", "debate", "drivers", "management", "models"])
    _patch_verdicts(monkeypatch, [_verdict_row("THESIS_STRENGTHENED")])

    res = await run_check_done(
        workflow="full-coverage",
        params={"ticker": "META", "workspace_dir": ".", "as_of": "2026-10-23"},
        backend=backend,
        workspace_id=WS,
        run_id="run-fc-r5-build",
        thread_id="short-fc",
    )
    assert seen_verify_cmds and "--expected-mode build" in seen_verify_cmds[0], seen_verify_cmds
    assert res["done"] is False
    assert any("模式" in m and "不一致" in m for m in res["missing"]), res["missing"]
    assert any("mode mismatch" in m or "DCF" in m for m in res["missing"]), res["missing"]


@pytest.mark.asyncio
async def test_p0b_r6_full_coverage_manual_requires_explicit_mode_and_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R6 #6: Manual `full-coverage` `dalton_check_done` (`manual=True`) requires explicit
    `params['mode']` (`build` or `update`). Missing or invalid `mode` fails closed instead of
    falling back to the self-reported ledger mode; SKILL.md manual example carries `mode`."""
    import importlib.util
    import shutil
    import subprocess
    import sys
    import openpyxl

    repo_root = Path(__file__).resolve().parents[3]
    fc_skill_text = (repo_root / "plugins" / "dalton" / "skills" / "dalton-full-coverage" / "SKILL.md").read_text(encoding="utf-8")
    assert '"mode": "<build|update>", "manual": true' in fc_skill_text

    scripts_src = repo_root / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"
    ws = tmp_path / "ws_fc_manual_r6"
    dst_scripts = ws / ".agents" / "skills" / "dalton-model" / "scripts"
    dst_scripts.mkdir(parents=True, exist_ok=True)
    for py_f in scripts_src.glob("*.py"):
        shutil.copy2(py_f, dst_scripts / py_f.name)

    if str(scripts_src) not in sys.path:
        sys.path.insert(0, str(scripts_src))
    spec = importlib.util.spec_from_file_location("_mchk_r6_cd", scripts_src / "model_check.py")
    assert spec and spec.loader
    mchk_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mchk_mod)

    r_rel = "research/2026-10-23-fc"
    xlsx_p = ws / "model" / "META-model-v01.xlsx"
    xlsx_p.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    wb.active.title = "README & Changelog"
    wb.active["A1"] = "v01"
    for sh in ("Facts", "Guidance vs Actual", "Street vs House", "Checks"):
        wb.create_sheet(sh)["A1"] = sh
    wb.save(xlsx_p)
    wb.close()

    # Manual ledger (run_id=None) claiming mode="update" on 4-sheet workbook
    mchk_mod.write_fallback_ledger(
        workspace_dir=ws,
        ticker="META",
        research_dir=ws / r_rel,
        candidate_path=xlsx_p,
        kind="modeling",
        failed_stages=["check", "consensus"],
        run_id=None,
        workflow="full-coverage",
        mode="update",
    )
    ledger_text = (ws / r_rel / "model_dump" / "model-verification.json").read_text(encoding="utf-8")

    memo_text = "# 深度备忘录\n" + "核心分析内容。" * 150
    memo_sha = _draft_hash(memo_text)
    base_files = {
        f"{r_rel}/facts.md": "<!-- FACTS-LEDGER\n{}\n-->\n" + "底表" * 300,
        f"{r_rel}/questions.md": "# 12 问\n" + "问题" * 150,
        f"{r_rel}/ea.md": "A" * 250 + "\n<!-- 完成 -->",
        f"{r_rel}/eb.md": "B" * 250 + "\n<!-- 完成 -->",
        f"{r_rel}/ec.md": "C" * 250 + "\n<!-- 完成 -->",
        f"{r_rel}/ed.md": "D" * 250 + "\n<!-- 完成 -->",
        f"{r_rel}/model_dump/model-verification.json": ledger_text,
        "model/META-model-v01.xlsx": "x" * 1200,
        "drafts/2026-10-23-memo.md": memo_text,
        "drafts/2026-10-23-memo.audit.md": f"# 数字核验报告\n- **草稿哈希**：`{memo_sha[:16]}…`\n",
        f"{r_rel}/knowledge-revision.json": json.dumps({"thesis": {"ops": [{"op": "set", "value": "x" * 40}]}}),
        f"{r_rel}/review.json": json.dumps(
            {"verdict": "pass", "summary": "ok", "items": _nine_items(), "must_fix": [], "draft_sha256": memo_sha},
            ensure_ascii=False,
        ),
    }
    _with_full_language_sidecars(base_files)

    run_env = {**os.environ, "PATH": f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}"}
    _patch_knowledge(monkeypatch, ["company", "thesis", "debate", "drivers", "management", "models"])
    _patch_verdicts(monkeypatch, [_verdict_row("THESIS_STRENGTHENED")])

    async def _run_manual(extra_params: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        seen_cmds: list[str] = []
        backend = _make_backend(base_files)
        backend.workspace_dir = str(ws)
        orig_exec = backend.aexecute.side_effect

        async def _exec(command: str, *, timeout: int | None = None) -> Any:
            if "model_check.py verify-done" in command:
                seen_cmds.append(command)
                proc = subprocess.run(
                    ["bash", "-c", command.replace("python3 ", f"{sys.executable} ")],
                    cwd=ws,
                    env=run_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )

                class _Resp:
                    def __init__(self, out: str, rc: int) -> None:
                        self.output = out
                        self.exit_code = rc

                return _Resp(proc.stdout + proc.stderr, proc.returncode)
            return await orig_exec(command, timeout=timeout)

        backend.aexecute.side_effect = _exec
        res = await run_check_done(
            workflow="full-coverage",
            params={"ticker": "META", "workspace_dir": ".", "as_of": "2026-10-23", "manual": True, **extra_params},
            backend=backend,
            workspace_id=WS,
            thread_id="short-fc-manual",
        )
        return res, seen_cmds

    # 1. Missing mode -> FAILS CLOSED (never falls back to self-reported ledger mode, even with model_path!)
    res_missing, cmds_missing = await _run_manual({})
    assert res_missing["done"] is False
    assert any("mode" in m for m in res_missing["missing"]), res_missing["missing"]
    assert cmds_missing and "--expected-mode" not in cmds_missing[0]

    res_missing_with_mp, _ = await _run_manual({"model_path": "model/META-model-v01.xlsx"})
    assert res_missing_with_mp["done"] is False
    assert any("mode" in m for m in res_missing_with_mp["missing"]), res_missing_with_mp["missing"]

    # 2. Invalid mode -> FAILS CLOSED
    res_invalid, _ = await _run_manual({"mode": "auto"})
    assert res_invalid["done"] is False
    assert any("params.mode 无效" in m for m in res_invalid["missing"]), res_invalid["missing"]

    # 3. mode="build" on tampered mode="update" 4-sheet workbook -> FAILS with mode mismatch & missing build sheets
    res_build, cmds_build = await _run_manual({"mode": "build"})
    assert res_build["done"] is False
    assert cmds_build and "--expected-mode build" in cmds_build[0]
    assert any("不一致" in m for m in res_build["missing"]), res_build["missing"]
    assert any("DCF" in m or "mode mismatch" in m for m in res_build["missing"]), res_build["missing"]

    # 4. mode="update" matching 4-sheet update workbook -> PASSES
    res_update, cmds_update = await _run_manual({"mode": "update"})
    assert cmds_update and "--expected-mode update" in cmds_update[0]
    assert res_update["done"] is True, res_update["missing"]


def _make_mcp_registry_spec(tools_by_server: dict[str, list[str]]) -> Any:
    from harness.core.mcp_registry import MCPRegistry
    from harness.core.mcp_schema import MCPToolInfo

    reg = create_autospec(MCPRegistry, instance=True)
    reg.config = None
    reg.get_all_tools.return_value = {
        srv: [
            MCPToolInfo(name=t, description="", input_schema={}, server_name=srv)
            for t in tool_names
        ]
        for srv, tool_names in tools_by_server.items()
    }
    return reg


@pytest.mark.asyncio
async def test_build_dalton_tools_check_done_uses_workspace_discovery_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`build_dalton_tools` threads `mcp_registry` into `dalton_check_done` on both
    `analyst` (`filesystem`) and `chief_of_staff` (`fs_and_cos_role`) branches:
    - Discovered connector -> `dalton-thesis-delta` & `dalton-sector-delta` enforce commit state (`last_run.json` / `updates.log`).
    - Empty discovery `{}` -> filters out undiscovered connector capabilities and passes on public-only closing contract without commit files.
    - `mcp_registry=None` -> falls back to process-level capabilities.
    """
    from src.dalton.tools import build_dalton_tools

    for var in (
        "APP_ENV",
        "DALTON_PROFILE",
        "DALTON_CAP_COMPANY_WIKI",
        "DALTON_CAP_SALES_NOTES",
        "DALTON_CAP_ALPHAENGINE",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "discord_only")

    _patch_knowledge(monkeypatch, [])
    _patch_verdicts(
        monkeypatch,
        [
            _verdict_row(
                "NO_CHANGE",
                "agenda",
                payoff={"changed": False, "reason": "none"},
            )
        ],
    )

    empty_backend = _make_backend({})
    cfg = {"configurable": {"workspace_id": WS, "user_id": "u-1", "thread_id": "short-1"}}

    def _delta_call(wf: str, params: dict[str, Any]) -> dict[str, Any]:
        return {
            "name": "dalton_check_done",
            "args": {"workflow": wf, "params": params},
            "id": "call-disc",
            "type": "tool_call",
        }

    # 1) Analyst + discovered connectors -> requires commit artifacts (last_run.json / updates.log)
    reg_discovered = _make_mcp_registry_spec(
        {
            "dalton_company_wiki": ["search", "read"],
            "dalton_sales_notes": ["search", "read"],
        }
    )
    analyst_discovered = {
        t.name: t
        for t in build_dalton_tools("analyst", empty_backend, mcp_registry=reg_discovered)
    }["dalton_check_done"]
    for wf, params in (
        ("dalton-thesis-delta", {"ticker": "META", "as_of": "2026-10-23"}),
        ("thesis-delta", {"ticker": "META", "as_of": "2026-10-23"}),
        ("dalton-sector-delta", {"sector": "semi", "as_of": "2026-10-23"}),
    ):
        res = json.loads((await analyst_discovered.ainvoke(_delta_call(wf, params), config=cfg)).content)
        assert res["done"] is False
        assert any("last_run.json" in m for m in res["missing"]), (wf, res["missing"])

    # 2) Analyst + empty discovery `{}` -> filters connectors out; public-only NO_CHANGE passes without commit files
    reg_empty = _make_mcp_registry_spec({})
    analyst_empty = {
        t.name: t
        for t in build_dalton_tools("analyst", empty_backend, mcp_registry=reg_empty)
    }["dalton_check_done"]
    for wf, params in (
        ("dalton-thesis-delta", {"ticker": "META", "as_of": "2026-10-23"}),
        ("dalton-sector-delta", {"sector": "semi", "as_of": "2026-10-23"}),
    ):
        res = json.loads((await analyst_empty.ainvoke(_delta_call(wf, params), config=cfg)).content)
        assert res["done"] is True, (wf, res["missing"])

    # 3) Analyst + mcp_registry=None -> falls back to process-level Everflow capabilities (requires commit files)
    analyst_none = {
        t.name: t
        for t in build_dalton_tools("analyst", empty_backend, mcp_registry=None)
    }["dalton_check_done"]
    res_none = json.loads(
        (
            await analyst_none.ainvoke(
                _delta_call("dalton-thesis-delta", {"ticker": "META", "as_of": "2026-10-23"}),
                config=cfg,
            )
        ).content
    )
    assert res_none["done"] is False
    assert any("last_run.json" in m for m in res_none["missing"]), res_none["missing"]

    # 4) Chief of Staff (`fs_and_cos_role` branch) also receives `mcp_registry` from `build_dalton_tools`
    spy_create = create_autospec(
        check_done_tools.create_check_done_tools,
        wraps=check_done_tools.create_check_done_tools,
    )
    monkeypatch.setattr(check_done_tools, "create_check_done_tools", spy_create)
    cos_tools = {
        t.name: t
        for t in build_dalton_tools("chief_of_staff", empty_backend, mcp_registry=reg_empty)
    }
    assert "dalton_check_done" in cos_tools
    assert spy_create.call_count == 1
    assert spy_create.call_args.kwargs["role"] == "chief_of_staff"
    assert spy_create.call_args.kwargs["mcp_registry"] is reg_empty
    cos_res = json.loads(
        (
            await cos_tools["dalton_check_done"].ainvoke(
                _tool_call("dalton-earnings-calendar"),
                config=cfg,
            )
        ).content
    )
    assert cos_res["done"] is False
    assert all("该角色" not in m for m in cos_res["missing"])
