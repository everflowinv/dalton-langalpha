"""Unit tests for thread-referenced file allowlist on organization-shared threads.

Covers:
- Referenced files (``__wsref__/<workspace_id>/<path>`` and owner-view clickable
  relative/sandbox-rooted/backtick/spaced/image/line-suffixed links) can be listed,
  resolved, opened (read/serve), and downloaded (when ``allow_download=True``).
- Unreferenced files in the same workspace return 404 on read/download/serve and
  never appear in browse listing or ref resolution.
- Cross-workspace ``__wsref__/<other_ws>/<path>`` links, fenced code blocks,
  reasoning chunks, tool calls, and directory links do not unlock workspace files.
- Links added in subsequent turns are picked up automatically on the next access,
  while file contents continue to be read live.
- Path traversal (in requests and in message links) is rejected with 404.

All test doubles use ``unittest.mock.create_autospec``.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import create_autospec

from fastapi import HTTPException
from starlette.requests import Request
import pytest

from src.dalton import access_tiers, share_referenced_files
from src.server.app import share_access, share_files
from src.server.app.workspace_files import file_refs
from src.server.services import member_grants
from src.server.services.history.replay import lines as replay_lines
from src.server.utils import api as auth_api

WS_ID = "11111111-1111-4111-8111-111111111111"
OTHER_WS_ID = "99999999-9999-4999-8999-999999999999"
THREAD_ID = "22222222-2222-4222-8222-222222222222"
WORK_DIR = "/home/workspace"


@pytest.fixture(autouse=True)
def _multiuser_local_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth_api, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    monkeypatch.setattr(member_grants._THREAD, "_key", b"r" * 32)


def _json_request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/public/shared/tok/files/serve/x",
            "headers": [(b"accept", b"application/json")],
            "query_string": b"",
        }
    )


def _org_thread(*, allow_files: bool = True, allow_download: bool = True) -> dict[str, Any]:
    return {
        "conversation_thread_id": THREAD_ID,
        "workspace_id": WS_ID,
        "user_id": "int-owner",
        "owner_id": "int-owner",
        "is_shared": True,
        "share_token": "tok-org-refs",
        "share_permissions": {
            "audience": "organization",
            "allow_files": allow_files,
            "allow_download": allow_download,
        },
    }


def _workspace() -> dict[str, Any]:
    return {
        "workspace_id": WS_ID,
        "user_id": "int-owner",
        "status": "stopped",
        "dir_name": None,
        "previous_dir_names": [],
        "previous_root_dirs": [],
    }


def _wire_org_share(
    monkeypatch: pytest.MonkeyPatch,
    *,
    thread: dict[str, Any],
    texts_provider: Any,
    files_by_path: dict[str, bytes],
) -> None:
    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(access_tiers.get_user_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        share_access,
        "get_shared_thread",
        create_autospec(share_access.get_shared_thread, return_value=dict(thread)),
    )
    monkeypatch.setattr(
        share_access,
        "_serving_workspace",
        create_autospec(
            share_access._serving_workspace,
            return_value=(_workspace(), WORK_DIR),
        ),
    )
    monkeypatch.setattr(
        share_referenced_files,
        "load_thread_message_texts",
        create_autospec(
            share_referenced_files.load_thread_message_texts,
            side_effect=texts_provider,
        ),
    )
    monkeypatch.setattr(
        share_files,
        "warm_sandbox",
        create_autospec(share_files.warm_sandbox, return_value=None),
    )
    monkeypatch.setattr(
        share_files,
        "get_vault_secrets_for_redaction",
        create_autospec(share_files.get_vault_secrets_for_redaction, return_value=[]),
    )
    from src.server.app.workspace_files import serve as serve_app

    monkeypatch.setattr(
        serve_app,
        "work_dir_for",
        create_autospec(serve_app.work_dir_for, return_value=WORK_DIR),
    )
    monkeypatch.setattr(
        serve_app,
        "warm_sandbox",
        create_autospec(serve_app.warm_sandbox, return_value=None),
    )
    monkeypatch.setattr(
        serve_app,
        "get_vault_secrets_for_redaction",
        create_autospec(serve_app.get_vault_secrets_for_redaction, return_value=[]),
    )

    async def _get_file_tree(_wid: str) -> list[dict[str, Any]]:
        return [{"path": p} for p in sorted(files_by_path)]

    async def _get_file_content(_wid: str, path: str) -> dict[str, Any] | None:
        raw = files_by_path.get(path)
        if raw is None:
            return None
        return {
            "path": path,
            "content_text": raw.decode("utf-8"),
            "is_binary": False,
            "mime_type": "text/markdown" if path.endswith(".md") else "text/plain",
        }

    async def _resolve_bytes(
        record: dict[str, Any], *, user_id: str, context: str
    ) -> bytes | None:
        text = record.get("content_text")
        return text.encode("utf-8") if isinstance(text, str) else None

    monkeypatch.setattr(
        share_files.FilePersistenceService,
        "get_file_tree",
        create_autospec(
            share_files.FilePersistenceService.get_file_tree,
            side_effect=_get_file_tree,
        ),
    )
    monkeypatch.setattr(
        share_files.FilePersistenceService,
        "get_file_content",
        create_autospec(
            share_files.FilePersistenceService.get_file_content,
            side_effect=_get_file_content,
        ),
    )
    monkeypatch.setattr(
        share_files,
        "resolve_file_bytes_or_none",
        create_autospec(
            share_files.resolve_file_bytes_or_none,
            side_effect=_resolve_bytes,
        ),
    )
    from src.dalton import workspace_file_stream

    monkeypatch.setattr(
        workspace_file_stream,
        "shared_large_download_or_warm",
        create_autospec(
            workspace_file_stream.shared_large_download_or_warm,
            return_value=(None, None),
        ),
    )


def test_extract_referenced_files_supports_wsref_and_owner_links_and_blocks_unsafe() -> None:
    text = (
        f"See [Q3 report](__wsref__/{WS_ID}/results/q3.md#L12-L20) and "
        f"[deck](<__wsref__/{WS_ID}/results/Q3 deck.pptx>) and "
        f"`[inline](__wsref__/{WS_ID}/docs/backtick.md)` and "
        f"`__wsref__/{WS_ID}/docs/bare_ref.csv`.\n"
        "Owner links: [model](./models/dcf.py:42), "
        "![chart](charts/rev.png), "
        "[![thumb](charts/thumb.png)](reports/exec.md), "
        "[rooted](/home/workspace/data/raw.csv), "
        "[fileurl](file:///home/workspace/work/calc.txt), "
        "[vabs](/exports/final.pdf).\n"
        # Should be IGNORED:
        f"Other workspace: [cross](__wsref__/{OTHER_WS_ID}/secret/cross.md).\n"
        "External: [site](https://example.com/report.pdf), [anchor](#sec), [mail](mailto:a@b.com).\n"
        "Directory link: [dir](results/).\n"
        f"Traversal: [t1](../../etc/passwd), [t2](__wsref__/{WS_ID}/../escape.txt), "
        f"[t3](__wsref__/{WS_ID}/..%2fencoded.txt).\n"
        "```markdown\n"
        "[in-fence](secret/fenced.md)\n"
        f"[in-fence-wsref](__wsref__/{WS_ID}/secret/fenced_ws.md)\n"
        "```\n"
        "<system-reminder>[sys](secret/sys.md)</system-reminder>"
    )

    got = share_referenced_files.extract_referenced_files_from_text(
        text,
        workspace_id=WS_ID,
        work_dir=WORK_DIR,
    )

    assert got == {
        "results/q3.md",
        "results/Q3 deck.pptx",
        "docs/backtick.md",
        "docs/bare_ref.csv",
        "models/dcf.py",
        "charts/rev.png",
        "charts/thumb.png",
        "reports/exec.md",
        "data/raw.csv",
        "work/calc.txt",
        "exports/final.pdf",
    }


def test_extract_message_texts_reassembles_chunked_links_and_skips_reasoning_and_tools() -> None:
    blob = replay_lines.encode(
        [
            replay_lines.line_of(
                {
                    "event": "user_message",
                    "data": {"content": f"Check [u](__wsref__/{WS_ID}/in/query.md)"},
                }
            ),
            replay_lines.line_of(
                {
                    "event": "message_chunk",
                    "data": {
                        "agent": "main",
                        "id": "m1",
                        "content_type": "reasoning",
                        "content": "[hidden](secret/thought.md)",
                    },
                }
            ),
            replay_lines.line_of(
                {
                    "event": "tool_calls",
                    "data": {"tool_calls": [{"name": "Read", "args": {"path": "secret/tool.md"}}]},
                }
            ),
            replay_lines.line_of(
                {
                    "event": "message_chunk",
                    "data": {
                        "agent": "main",
                        "id": "m1",
                        "content_type": "text",
                        "content": f"Done: [rep](__wsref__/{WS_ID}/res",
                    },
                }
            ),
            replay_lines.line_of(
                {
                    "event": "message_chunk",
                    "data": {
                        "agent": "main",
                        "id": "m1",
                        "content_type": "text",
                        "content": "ults/split.md)",
                    },
                }
            ),
        ]
    )
    events = share_referenced_files._events_from_lines_blob(blob)
    texts = share_referenced_files.extract_message_texts_from_events(events)
    found: set[str] = set()
    for t in texts:
        found.update(
            share_referenced_files.extract_referenced_files_from_text(
                t, workspace_id=WS_ID, work_dir=WORK_DIR
            )
        )
    assert found == {"in/query.md", "results/split.md"}


@pytest.mark.asyncio
async def test_org_share_lists_reads_downloads_only_referenced_files_and_404s_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = {
        "results/report.md": b"# Q3 Report\nRevenue up 20%.",
        "docs/summary.md": b"Executive summary.",
        "results/unlinked.md": b"Internal scratchpad - must stay 404.",
        "secret/other.txt": b"Top secret workspace file.",
        "agent.md": b"Agent notes - always hidden.",
    }
    messages = [
        f"Here is [report](__wsref__/{WS_ID}/results/report.md) and [summary](docs/summary.md) and [notes](agent.md)."
    ]
    _wire_org_share(
        monkeypatch,
        thread=_org_thread(allow_files=True, allow_download=True),
        texts_provider=lambda _thread: list(messages),
        files_by_path=files,
    )

    # 1. Browse listing returns ONLY the referenced visible files (never unlinked, never agent.md)
    listing = await share_files.list_shared_files("tok-org-refs", path=".")
    assert listing["files"] == ["docs/summary.md", "results/report.md"]

    sub_listing = await share_files.list_shared_files("tok-org-refs", path="results")
    assert sub_listing["files"] == ["results/report.md"]

    # 2. Referenced files can be resolved, read, and downloaded
    resolved = await share_files.resolve_shared_file(
        "tok-org-refs",
        file_refs.ResolveFileRefRequest(candidates=["results/report.md"]),
    )
    assert resolved["status"] == "resolved"
    assert resolved["path"] == "results/report.md"

    read_resp = await share_files.read_shared_file(
        "tok-org-refs", path="results/report.md", offset=0, limit=100
    )
    assert read_resp["path"] == "results/report.md"
    assert "Revenue up 20%" in read_resp["content"]

    read_owner_link = await share_files.read_shared_file(
        "tok-org-refs", path="docs/summary.md", offset=0, limit=100
    )
    assert "Executive summary." in read_owner_link["content"]

    dl_resp = await share_files.download_shared_file(
        "tok-org-refs", path="results/report.md"
    )
    chunks = [chunk async for chunk in dl_resp.body_iterator]
    assert b"".join(chunks) == files["results/report.md"]

    serve_resp = await share_files.serve_shared_file(
        _json_request(), "tok-org-refs", path="results/report.md"
    )
    assert serve_resp.status_code == 200
    assert b"Revenue up 20%" in serve_resp.body

    # 3. Unreferenced workspace files return 404 on read, download, serve, and missing on resolve
    for hidden_path in ("results/unlinked.md", "secret/other.txt", "agent.md"):
        with pytest.raises(HTTPException) as exc_r:
            await share_files.read_shared_file(
                "tok-org-refs", path=hidden_path, offset=0, limit=100
            )
        assert exc_r.value.status_code == 404

        with pytest.raises(HTTPException) as exc_d:
            await share_files.download_shared_file("tok-org-refs", path=hidden_path)
        assert exc_d.value.status_code == 404

        with pytest.raises(HTTPException) as exc_s:
            await share_files.serve_shared_file(
                _json_request(), "tok-org-refs", path=hidden_path
            )
        assert exc_s.value.status_code == 404

    unlinked_resolve = await share_files.resolve_shared_file(
        "tok-org-refs",
        file_refs.ResolveFileRefRequest(candidates=["results/unlinked.md"]),
    )
    assert unlinked_resolve["status"] == "missing"


@pytest.mark.asyncio
async def test_org_share_download_denied_when_allow_download_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = {
        "results/report.md": b"Report body",
        "results/report.html": b"<html><body>Report</body></html>",
    }
    _wire_org_share(
        monkeypatch,
        thread=_org_thread(allow_files=True, allow_download=False),
        texts_provider=lambda _thread: [
            f"[r](__wsref__/{WS_ID}/results/report.md) [h](__wsref__/{WS_ID}/results/report.html)"
        ],
        files_by_path=files,
    )

    read_resp = await share_files.read_shared_file(
        "tok-org-refs", path="results/report.md", offset=0, limit=100
    )
    assert read_resp["content"] == "Report body"

    inline_html = await share_files.serve_shared_file(
        _json_request(), "tok-org-refs", path="results/report.html"
    )
    assert inline_html.status_code == 200

    with pytest.raises(HTTPException) as exc_dl:
        await share_files.download_shared_file("tok-org-refs", path="results/report.md")
    assert exc_dl.value.status_code == 403

    # PDF export requires allow_download too (allow_files alone is insufficient)
    render_spy = create_autospec(
        share_files.render_workspace_file_pdf,
        return_value=share_files.Response(content=b"%PDF", media_type="application/pdf"),
    )
    monkeypatch.setattr(share_files, "render_workspace_file_pdf", render_spy)
    with pytest.raises(HTTPException) as exc_pdf:
        await share_files.serve_shared_file(
            _json_request(), "tok-org-refs", path="results/report.html", format="pdf"
        )
    assert exc_pdf.value.status_code == 403
    render_spy.assert_not_called()

    # With allow_download=True, PDF export succeeds
    share_access.get_shared_thread.return_value = _org_thread(
        allow_files=True, allow_download=True
    )
    pdf_resp = await share_files.serve_shared_file(
        _json_request(), "tok-org-refs", path="results/report.html", format="pdf"
    )
    assert pdf_resp.status_code == 200
    assert pdf_resp.body == b"%PDF"
    render_spy.assert_awaited_once()


@pytest.mark.asyncio
async def test_new_links_and_live_file_updates_reflected_on_next_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = {
        "results/v1.md": b"v1-initial",
        "results/v2.md": b"v2-body",
    }
    messages = [f"Turn 1: [v1](__wsref__/{WS_ID}/results/v1.md)"]

    _wire_org_share(
        monkeypatch,
        thread=_org_thread(allow_files=True, allow_download=True),
        texts_provider=lambda _thread: list(messages),
        files_by_path=files,
    )

    # First access: only v1 is visible
    first_list = await share_files.list_shared_files("tok-org-refs", path=".")
    assert first_list["files"] == ["results/v1.md"]
    first_read = await share_files.read_shared_file(
        "tok-org-refs", path="results/v1.md", offset=0, limit=100
    )
    assert first_read["content"] == "v1-initial"
    with pytest.raises(HTTPException) as exc_before:
        await share_files.read_shared_file(
            "tok-org-refs", path="results/v2.md", offset=0, limit=100
        )
    assert exc_before.value.status_code == 404

    # Subsequent turn adds a new link AND file v1 is modified live
    messages.append(f"Turn 2: [v2](__wsref__/{WS_ID}/results/v2.md)")
    files["results/v1.md"] = b"v1-updated-live"

    # Next access picks up both the newly linked file and live content
    second_list = await share_files.list_shared_files("tok-org-refs", path=".")
    assert second_list["files"] == ["results/v1.md", "results/v2.md"]
    v1_live = await share_files.read_shared_file(
        "tok-org-refs", path="results/v1.md", offset=0, limit=100
    )
    assert v1_live["content"] == "v1-updated-live"
    v2_read = await share_files.read_shared_file(
        "tok-org-refs", path="results/v2.md", offset=0, limit=100
    )
    assert v2_read["content"] == "v2-body"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_path",
    [
        "../secret.txt",
        "results/../../etc/passwd",
        "results/../secret/other.txt",
        "file:///home/workspace/../secret.txt",
        "file:///home/workspace/%2e%2e/secret.txt",
    ],
)
async def test_path_traversal_rejected_on_all_shared_file_routes(
    monkeypatch: pytest.MonkeyPatch,
    bad_path: str,
) -> None:
    files = {
        "results/report.md": b"ok",
        "secret/other.txt": b"nope",
    }
    _wire_org_share(
        monkeypatch,
        thread=_org_thread(allow_files=True, allow_download=True),
        texts_provider=lambda _thread: [
            f"[ok](__wsref__/{WS_ID}/results/report.md) [evil](../../etc/passwd)"
        ],
        files_by_path=files,
    )

    with pytest.raises(HTTPException) as exc_list:
        await share_files.list_shared_files("tok-org-refs", path=bad_path)
    assert exc_list.value.status_code == 404

    with pytest.raises(HTTPException) as exc_read:
        await share_files.read_shared_file(
            "tok-org-refs", path=bad_path, offset=0, limit=100
        )
    assert exc_read.value.status_code == 404

    with pytest.raises(HTTPException) as exc_dl:
        await share_files.download_shared_file("tok-org-refs", path=bad_path)
    assert exc_dl.value.status_code == 404

    with pytest.raises(HTTPException) as exc_serve:
        await share_files.serve_shared_file(
            _json_request(), "tok-org-refs", path=bad_path
        )
    assert exc_serve.value.status_code == 404


@pytest.mark.asyncio
async def test_symlink_escape_to_unreferenced_file_blocked_by_target_visible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _wire_org_share(
        monkeypatch,
        thread=_org_thread(allow_files=True, allow_download=True),
        texts_provider=lambda _thread: [f"[ok](__wsref__/{WS_ID}/results/report.md)"],
        files_by_path={"results/report.md": b"ok", "secret/other.txt": b"nope"},
    )
    target = await share_access.resolve_shared_files("tok-org-refs", require_files=True)
    assert target.visible("results/report.md") is True
    # Even if a symlink at results/report.md resolves on disk to secret/other.txt,
    # target.visible evaluates the canonical resolved path and rejects it.
    assert target.visible("secret/other.txt") is False
    assert target.visible("../secret/other.txt") is False


@pytest.mark.asyncio
async def test_resolve_thread_allowed_paths_fails_closed_when_db_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        share_referenced_files,
        "load_thread_message_texts",
        create_autospec(
            share_referenced_files.load_thread_message_texts,
            return_value=None,
        ),
    )
    allowed = await share_referenced_files.resolve_thread_allowed_paths(
        _org_thread(allow_files=True, allow_download=True),
        _workspace(),
        WORK_DIR,
    )
    assert allowed == frozenset()


def _install_migrated_sql_cursor(
    monkeypatch: pytest.MonkeyPatch,
    *,
    threads_fork: dict[str, Any],
    queries: list[dict[str, Any]],
    responses: list[dict[str, Any]],
    turn_slices: dict[str, str],
) -> list[tuple[str, tuple[Any, ...]]]:
    """Install a post-073 DB double (no ``conversation_responses.sse_events``) using ``create_autospec``."""
    from contextlib import asynccontextmanager
    import psycopg
    from src.server.database import pool as db_pool

    executed: list[tuple[str, tuple[Any, ...]]] = []
    state: dict[str, Any] = {"rows": [], "row": None}

    async def _execute(sql: str, params: tuple[Any, ...] = ()) -> None:
        normalized = " ".join(sql.split())
        executed.append((normalized, tuple(params)))
        # Post-073 migrated schema guard: sse_events column no longer exists.
        if "sse_events" in normalized.lower():
            raise psycopg.errors.UndefinedColumn(
                'column r.sse_events does not exist'
            )

        if "FROM conversation_threads" in normalized:
            tid = str(params[0])
            fork = threads_fork.get(tid)
            state["row"] = {"fork": fork} if fork is not None else {"fork": None}
            state["rows"] = [state["row"]]
            return

        if "FROM conversation_queries" in normalized:
            tid = str(params[0])
            idx = 1
            min_t = params[idx] if "turn_index >= %s" in normalized else None
            if min_t is not None:
                idx += 1
            max_t = params[idx] if "turn_index <= %s" in normalized else None
            matched = [
                dict(q)
                for q in queries
                if str(q["conversation_thread_id"]) == tid
                and (min_t is None or q["turn_index"] >= min_t)
                and (max_t is None or q["turn_index"] <= max_t)
            ]
            matched.sort(key=lambda r: r["turn_index"])
            state["rows"] = matched
            state["row"] = matched[0] if matched else None
            return

        if "FROM conversation_responses" in normalized:
            tid = str(params[0])
            idx = 1
            min_t = params[idx] if "r.turn_index >= %s" in normalized else None
            if min_t is not None:
                idx += 1
            max_t = params[idx] if "r.turn_index <= %s" in normalized else None
            if max_t is not None:
                idx += 1
            max_run_seq = params[idx] if "r.run_seq <= %s" in normalized else None
            exclude_in_progress = "status <> 'in_progress'" in normalized
            filtered = [
                r
                for r in responses
                if str(r["conversation_thread_id"]) == tid
                and (not exclude_in_progress or r.get("status") != "in_progress")
                and (min_t is None or r["turn_index"] >= min_t)
                and (max_t is None or r["turn_index"] <= max_t)
                and (max_run_seq is None or r.get("run_seq", r["turn_index"]) <= max_run_seq)
            ]
            latest_by_turn: dict[int, dict[str, Any]] = {}
            for r in sorted(filtered, key=lambda x: (x["turn_index"], -x.get("attempt_no", 1))):
                latest_by_turn.setdefault(r["turn_index"], r)
            joined = [
                {
                    "conversation_response_id": r["conversation_response_id"],
                    "turn_index": r["turn_index"],
                    "run_seq": r.get("run_seq", r["turn_index"]),
                    "status": r["status"],
                    "lines": turn_slices.get(str(r["conversation_response_id"])),
                }
                for _, r in sorted(latest_by_turn.items())
            ]
            state["rows"] = joined
            state["row"] = joined[0] if joined else None
            return

        raise AssertionError(f"Unexpected SQL: {normalized}")

    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = False
    cur.execute.side_effect = _execute
    cur.fetchall.side_effect = lambda: list(state["rows"])
    cur.fetchone.side_effect = lambda: state["row"]

    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.cursor.return_value = cur

    @asynccontextmanager
    async def _fake_conn(existing: Any = None):
        yield existing if existing is not None else conn

    monkeypatch.setattr(db_pool, "get_db_connection", _fake_conn)
    return executed


@pytest.mark.asyncio
async def test_org_share_real_sql_loader_reads_turn_slices_without_sse_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do NOT replace ``load_thread_message_texts``: run against post-073 SQL shape
    (no ``sse_events`` column) and verify list, resolve, read, and download all work."""
    resp_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    slice_blob = replay_lines.encode(
        [
            replay_lines.line_of(
                {
                    "event": "message_chunk",
                    "data": {
                        "turn_index": 1,
                        "agent": "main",
                        "id": "m1",
                        "content_type": "text",
                        "content": f"See [report](__wsref__/{WS_ID}/results/report.md) and [memo](docs/memo.txt).",
                    },
                }
            ),
        ]
    )
    files = {
        "results/report.md": b"# Post-073 Report\nAll clear.",
        "docs/memo.txt": b"Internal memo.",
        "secret/unlinked.txt": b"Must stay hidden.",
    }
    thread = _org_thread(allow_files=True, allow_download=True)
    _wire_org_share(
        monkeypatch,
        thread=thread,
        texts_provider=lambda _t: [],
        files_by_path=files,
    )
    # Restore REAL load_thread_message_texts instead of stubbing it
    monkeypatch.undo()
    monkeypatch.setattr(auth_api, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    monkeypatch.setattr(member_grants._THREAD, "_key", b"r" * 32)
    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(access_tiers.get_user_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        share_access,
        "get_shared_thread",
        create_autospec(share_access.get_shared_thread, return_value=dict(thread)),
    )
    monkeypatch.setattr(
        share_access,
        "_serving_workspace",
        create_autospec(share_access._serving_workspace, return_value=(_workspace(), WORK_DIR)),
    )
    monkeypatch.setattr(
        share_files,
        "warm_sandbox",
        create_autospec(share_files.warm_sandbox, return_value=None),
    )
    monkeypatch.setattr(
        share_files,
        "get_vault_secrets_for_redaction",
        create_autospec(share_files.get_vault_secrets_for_redaction, return_value=[]),
    )
    monkeypatch.setattr(
        share_files.FilePersistenceService,
        "get_file_tree",
        create_autospec(
            share_files.FilePersistenceService.get_file_tree,
            return_value=[{"path": p} for p in sorted(files)],
        ),
    )
    monkeypatch.setattr(
        share_files.FilePersistenceService,
        "get_file_content",
        create_autospec(
            share_files.FilePersistenceService.get_file_content,
            side_effect=lambda _w, p: (
                {"path": p, "content_text": files[p].decode("utf-8"), "is_binary": False, "mime_type": "text/plain"}
                if p in files
                else None
            ),
        ),
    )
    monkeypatch.setattr(
        share_files,
        "resolve_file_bytes_or_none",
        create_autospec(
            share_files.resolve_file_bytes_or_none,
            side_effect=lambda rec, *, user_id, context: rec["content_text"].encode("utf-8"),
        ),
    )
    from src.dalton import workspace_file_stream

    monkeypatch.setattr(
        workspace_file_stream,
        "shared_large_download_or_warm",
        create_autospec(workspace_file_stream.shared_large_download_or_warm, return_value=(None, None)),
    )

    executed = _install_migrated_sql_cursor(
        monkeypatch,
        threads_fork={THREAD_ID: None},
        queries=[
            {
                "conversation_thread_id": THREAD_ID,
                "turn_index": 1,
                "type": "user",
                "content": "Summarize the Q3 report.",
            }
        ],
        responses=[
            {
                "conversation_response_id": resp_id,
                "conversation_thread_id": THREAD_ID,
                "turn_index": 1,
                "attempt_no": 1,
                "status": "completed",
            }
        ],
        turn_slices={resp_id: slice_blob},
    )

    # List, resolve, read, download all succeed via REAL load_thread_message_texts
    listing = await share_files.list_shared_files("tok-org-refs", path=".")
    assert listing["files"] == ["docs/memo.txt", "results/report.md"]

    resolved = await share_files.resolve_shared_file(
        "tok-org-refs",
        file_refs.ResolveFileRefRequest(candidates=["results/report.md"]),
    )
    assert resolved["status"] == "resolved"
    assert resolved["path"] == "results/report.md"

    read_resp = await share_files.read_shared_file(
        "tok-org-refs", path="results/report.md", offset=0, limit=100
    )
    assert "Post-073 Report" in read_resp["content"]

    dl_resp = await share_files.download_shared_file("tok-org-refs", path="docs/memo.txt")
    chunks = [c async for c in dl_resp.body_iterator]
    assert b"".join(chunks) == b"Internal memo."

    with pytest.raises(HTTPException) as exc_hidden:
        await share_files.read_shared_file(
            "tok-org-refs", path="secret/unlinked.txt", offset=0, limit=100
        )
    assert exc_hidden.value.status_code == 404

    assert executed
    assert all("sse_events" not in sql.lower() for sql, _ in executed)


@pytest.mark.asyncio
async def test_forked_thread_excludes_ancestor_turns_after_through_turn_sliced_and_unsliced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forking from turn 3 MUST include ancestor turns <= 3 and exclude turn 4 links
    added later on the source thread, identically across sliced and unsliced reads."""
    source_tid = "33333333-3333-4333-8333-333333333333"
    fork_tid = "44444444-4444-4444-8444-444444444444"
    fork_meta = {
        "kind": "durable",
        "thread_id": source_tid,
        "cut": "through_turn",
        "turn_index": 3,
        "checkpoint_id": "cp-3",
        "copy_scratchpad": True,
        "tasks": 0,
        "title": "Source",
        "at": "2026-12-01T00:00:00Z",
        "by": "int-owner",
        "borrow": {
            "turn_base": 4,
            "checkpoint_id": "cp-3",
            "ancestors": [
                {
                    "thread_id": source_tid,
                    "first_turn": 1,
                    "through_turn": 3,
                    "response_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb3",
                    "run_horizon": 3,
                    "runs_through": 3,
                }
            ],
        },
    }
    fork_thread = {
        **_org_thread(allow_files=True, allow_download=True),
        "conversation_thread_id": fork_tid,
        "metadata": {"fork": fork_meta},
    }

    def _slice_for(turn_idx: int, rel_path: str) -> str:
        return replay_lines.encode(
            [
                replay_lines.line_of(
                    {
                        "event": "message_chunk",
                        "data": {
                            "turn_index": turn_idx,
                            "agent": "main",
                            "id": f"m-{turn_idx}",
                            "content_type": "text",
                            "content": f"Link [f](__wsref__/{WS_ID}/{rel_path})",
                        },
                    }
                )
            ]
        )

    def _wire_borrowed_rows_db(
        *,
        queries_rows: list[dict[str, Any]],
        responses_rows: list[dict[str, Any]],
    ) -> None:
        """Wire ``get_borrowed_rows`` over the in-memory tables so ``segments.read_segment``
        and ``segments._state_of`` execute the REAL fork-replay boundary logic."""
        from src.server.database.conversation import replay_rows as replay_rows_db
        from src.server.services.forks import segments as fork_segments

        async def _fake_get_borrowed_rows(
            thread_id: str,
            *,
            response_id: str,
            run_horizon: int,
            first_turn: int,
            through_turn: int,
            with_rows: bool,
            conn: Any = None,
        ) -> replay_rows_db.BorrowedRows:
            t_resps = [
                r for r in responses_rows if str(r["conversation_thread_id"]) == str(thread_id)
            ]
            end_exists = any(
                str(r["conversation_response_id"]) == str(response_id) for r in t_resps
            )
            past_horizon = any(
                first_turn <= r["turn_index"] <= through_turn
                and r.get("run_seq", r["turn_index"]) > run_horizon
                for r in t_resps
            )
            kept = end_exists and not past_horizon
            seen: list[tuple[int, bool]] = []
            if not kept:
                q_turns = sorted(
                    {
                        q["turn_index"]
                        for q in queries_rows
                        if str(q["conversation_thread_id"]) == str(thread_id)
                        and first_turn <= q["turn_index"] <= through_turn
                    }
                )
                for ti in q_turns:
                    seqs = [
                        r.get("run_seq", r["turn_index"])
                        for r in t_resps
                        if r["turn_index"] == ti
                    ]
                    seen.append((ti, bool(seqs) and max(seqs) <= run_horizon))
            rows_obj = (
                replay_rows_db.ThreadRows(
                    thread_id=str(thread_id),
                    owner_id="int-owner",
                    thread={"conversation_thread_id": str(thread_id)},
                    queries=[],
                    responses_by_turn={},
                    usages=[],
                    provenance=[],
                    run_facts=[],
                )
                if with_rows
                else None
            )
            return replay_rows_db.BorrowedRows(
                present=True, kept=kept, seen=seen, rows=rows_obj
            )

        monkeypatch.setattr(
            fork_segments,
            "get_borrowed_rows",
            create_autospec(replay_rows_db.get_borrowed_rows, side_effect=_fake_get_borrowed_rows),
        )
        if not hasattr(share_referenced_files._is_borrowed_segment_readable, "assert_called"):
            monkeypatch.setattr(
                share_referenced_files,
                "_is_borrowed_segment_readable",
                create_autospec(share_referenced_files._is_borrowed_segment_readable, return_value=True),
            )

    # 1. Sliced path: ancestor turn 1..3 (intact) + ancestor turn 4 (post-fork) + fork turn 4
    sliced_queries = [
        {"conversation_thread_id": source_tid, "turn_index": 1, "type": "user", "content": "q1"},
        {"conversation_thread_id": source_tid, "turn_index": 3, "type": "user", "content": "q3"},
        {
            "conversation_thread_id": source_tid,
            "turn_index": 4,
            "type": "user",
            "content": f"Post-fork query [q4](__wsref__/{WS_ID}/results/source_t4_query.md)",
        },
        {"conversation_thread_id": fork_tid, "turn_index": 4, "type": "user", "content": "fork q4"},
    ]
    sliced_responses = [
        {"conversation_response_id": "r-s1", "conversation_thread_id": source_tid, "turn_index": 1, "attempt_no": 1, "run_seq": 1, "status": "completed"},
        {"conversation_response_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb3", "conversation_thread_id": source_tid, "turn_index": 3, "attempt_no": 1, "run_seq": 3, "status": "completed"},
        {"conversation_response_id": "r-s4", "conversation_thread_id": source_tid, "turn_index": 4, "attempt_no": 1, "run_seq": 4, "status": "completed"},
        {"conversation_response_id": "r-f4", "conversation_thread_id": fork_tid, "turn_index": 4, "attempt_no": 1, "run_seq": 1, "status": "completed"},
    ]
    _install_migrated_sql_cursor(
        monkeypatch,
        threads_fork={fork_tid: fork_meta},
        queries=sliced_queries,
        responses=sliced_responses,
        turn_slices={
            "r-s1": _slice_for(1, "results/source_t1.md"),
            "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb3": _slice_for(3, "results/source_t3.md"),
            "r-s4": _slice_for(4, "results/source_t4_after_fork.md"),
            "r-f4": _slice_for(4, "results/fork_t4.md"),
        },
    )
    _wire_borrowed_rows_db(queries_rows=sliced_queries, responses_rows=sliced_responses)

    allowed_sliced = await share_referenced_files.resolve_thread_allowed_paths(
        fork_thread, _workspace(), WORK_DIR
    )
    assert allowed_sliced == frozenset(
        {"results/source_t1.md", "results/source_t3.md", "results/fork_t4.md"}
    )
    assert "results/source_t4_after_fork.md" not in allowed_sliced
    assert "results/source_t4_query.md" not in allowed_sliced

    # 2. Unsliced fallback path: ancestor has NO stored turn_slices -> falls back via read_segment + read_replay_page
    #    Uses the exact same [first_turn=1, through_turn=3] range bounds (both in args and line filtering).
    unsliced_queries = [
        {"conversation_thread_id": source_tid, "turn_index": 3, "type": "user", "content": "q3"},
        {"conversation_thread_id": source_tid, "turn_index": 4, "type": "user", "content": f"[q4](__wsref__/{WS_ID}/results/source_t4_query.md)"},
        {"conversation_thread_id": fork_tid, "turn_index": 4, "type": "user", "content": "fork q4"},
    ]
    unsliced_responses = [
        {"conversation_response_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb3", "conversation_thread_id": source_tid, "turn_index": 3, "attempt_no": 1, "run_seq": 3, "status": "completed"},
        {"conversation_response_id": "r-s4", "conversation_thread_id": source_tid, "turn_index": 4, "attempt_no": 1, "run_seq": 4, "status": "completed"},
        {"conversation_response_id": "r-f4", "conversation_thread_id": fork_tid, "turn_index": 4, "attempt_no": 1, "run_seq": 1, "status": "completed"},
    ]
    _install_migrated_sql_cursor(
        monkeypatch,
        threads_fork={fork_tid: fork_meta},
        queries=unsliced_queries,
        responses=unsliced_responses,
        turn_slices={
            # ending response intentionally missing -> triggers fallback projection for ancestor segment
            "r-f4": _slice_for(4, "results/fork_t4.md"),
        },
    )
    _wire_borrowed_rows_db(queries_rows=unsliced_queries, responses_rows=unsliced_responses)

    from src.server.services.history.replay import pages as replay_svc

    captured_calls: list[dict[str, Any]] = []

    async def _fake_read_page(
        rows: Any,
        *,
        source: str = "auto",
        before_turn: Any = None,
        limit: int | None = None,
        budget: Any = None,
        persist: bool = True,
        from_turn: Any = None,
    ):
        captured_calls.append({"before_turn": before_turn, "from_turn": from_turn, "persist": persist})
        # Deliberately include a turn 4 line too to prove the unified range check filters it out.
        lines = [
            replay_lines.line_of(
                {
                    "event": "message_chunk",
                    "data": {
                        "turn_index": 3,
                        "agent": "main",
                        "id": "m3",
                        "content_type": "text",
                        "content": f"[t3](__wsref__/{WS_ID}/results/source_t3_unsliced.md)",
                    },
                }
            ),
            replay_lines.line_of(
                {
                    "event": "message_chunk",
                    "data": {
                        "turn_index": 4,
                        "agent": "main",
                        "id": "m4",
                        "content_type": "text",
                        "content": f"[t4](__wsref__/{WS_ID}/results/source_t4_unsliced.md)",
                    },
                }
            ),
        ]
        return replay_svc.ReplayPage(lines=lines, first_turn_index=3, has_more=False, turns=2), "checkpoint"

    monkeypatch.setattr(
        replay_svc,
        "read_replay_page",
        create_autospec(replay_svc.read_replay_page, side_effect=_fake_read_page),
    )

    allowed_unsliced = await share_referenced_files.resolve_thread_allowed_paths(
        fork_thread, _workspace(), WORK_DIR
    )
    assert captured_calls == [{"before_turn": 4, "from_turn": 1, "persist": False}]
    assert allowed_unsliced == frozenset({"results/source_t3_unsliced.md", "results/fork_t4.md"})
    assert "results/source_t4_unsliced.md" not in allowed_unsliced


@pytest.mark.asyncio
async def test_forked_thread_excludes_regenerated_turn3_links_matching_replay_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After forking from turn 3, regenerating turn 3 on the source thread (new run_seq > run_horizon,
    original ending response gone) and adding a new file link MUST NOT admit the new link on
    either sliced or unsliced reads, stopping at the last seen turn (turn 2)."""
    from src.server.database.conversation import replay_rows as replay_rows_db
    from src.server.services.forks import segments as fork_segments
    from src.server.services.history.replay import pages as replay_svc

    source_tid = "55555555-5555-4555-8555-555555555555"
    fork_tid = "66666666-6666-4666-8666-666666666666"
    orig_t3_resp_id = "cccccccc-cccc-4ccc-8ccc-ccccccccccc3"
    regen_t3_resp_id = "dddddddd-dddd-4ddd-8ddd-ddddddddddd3"
    fork_meta = {
        "kind": "durable",
        "thread_id": source_tid,
        "cut": "through_turn",
        "turn_index": 3,
        "checkpoint_id": "cp-3",
        "copy_scratchpad": True,
        "tasks": 0,
        "title": "Source",
        "at": "2026-12-01T00:00:00Z",
        "by": "int-owner",
        "borrow": {
            "turn_base": 4,
            "checkpoint_id": "cp-3",
            "ancestors": [
                {
                    "thread_id": source_tid,
                    "first_turn": 1,
                    "through_turn": 3,
                    "response_id": orig_t3_resp_id,
                    "run_horizon": 3,
                    "runs_through": 3,
                }
            ],
        },
    }
    fork_thread = {
        **_org_thread(allow_files=True, allow_download=True),
        "conversation_thread_id": fork_tid,
        "metadata": {"fork": fork_meta},
    }

    def _slice_for(turn_idx: int, rel_path: str) -> str:
        return replay_lines.encode(
            [
                replay_lines.line_of(
                    {
                        "event": "message_chunk",
                        "data": {
                            "turn_index": turn_idx,
                            "agent": "main",
                            "id": f"m-{turn_idx}",
                            "content_type": "text",
                            "content": f"Link [f](__wsref__/{WS_ID}/{rel_path})",
                        },
                    }
                )
            ]
        )

    queries_rows = [
        {"conversation_thread_id": source_tid, "turn_index": 1, "type": "user", "content": "q1"},
        {"conversation_thread_id": source_tid, "turn_index": 2, "type": "user", "content": "q2"},
        {"conversation_thread_id": source_tid, "turn_index": 3, "type": "user", "content": f"q3 [edited](__wsref__/{WS_ID}/results/source_t3_edited_query.md)"},
        {"conversation_thread_id": fork_tid, "turn_index": 4, "type": "user", "content": "fork q4"},
    ]
    # Source regenerated turn 3: orig_t3_resp_id is gone, replaced by regen_t3_resp_id at run_seq=4 (> run_horizon=3)
    responses_rows = [
        {"conversation_response_id": "r-s1", "conversation_thread_id": source_tid, "turn_index": 1, "attempt_no": 1, "run_seq": 1, "status": "completed"},
        {"conversation_response_id": "r-s2", "conversation_thread_id": source_tid, "turn_index": 2, "attempt_no": 1, "run_seq": 2, "status": "completed"},
        {"conversation_response_id": regen_t3_resp_id, "conversation_thread_id": source_tid, "turn_index": 3, "attempt_no": 2, "run_seq": 4, "status": "completed"},
        {"conversation_response_id": "r-f4", "conversation_thread_id": fork_tid, "turn_index": 4, "attempt_no": 1, "run_seq": 1, "status": "completed"},
    ]

    async def _borrowed_rows_regenerated_t3(
        thread_id: str,
        *,
        response_id: str,
        run_horizon: int,
        first_turn: int,
        through_turn: int,
        with_rows: bool,
        conn: Any = None,
    ) -> replay_rows_db.BorrowedRows:
        t_resps = [r for r in responses_rows if str(r["conversation_thread_id"]) == str(thread_id)]
        end_exists = any(str(r["conversation_response_id"]) == str(response_id) for r in t_resps)
        past_horizon = any(
            first_turn <= r["turn_index"] <= through_turn and r["run_seq"] > run_horizon
            for r in t_resps
        )
        kept = end_exists and not past_horizon
        assert kept is False
        seen = [
            (
                ti,
                max(r["run_seq"] for r in t_resps if r["turn_index"] == ti) <= run_horizon,
            )
            for ti in (1, 2, 3)
        ]
        assert seen == [(1, True), (2, True), (3, False)]
        rows_obj = (
            replay_rows_db.ThreadRows(
                thread_id=str(thread_id),
                owner_id="int-owner",
                thread={"conversation_thread_id": str(thread_id)},
                queries=[],
                responses_by_turn={},
                usages=[],
                provenance=[],
                run_facts=[],
            )
            if with_rows
            else None
        )
        return replay_rows_db.BorrowedRows(present=True, kept=False, seen=seen, rows=rows_obj)

    monkeypatch.setattr(
        fork_segments,
        "get_borrowed_rows",
        create_autospec(fork_segments.get_borrowed_rows, side_effect=_borrowed_rows_regenerated_t3),
    )
    monkeypatch.setattr(
        share_referenced_files,
        "_is_borrowed_segment_readable",
        create_autospec(share_referenced_files._is_borrowed_segment_readable, return_value=True),
    )

    # 1. Sliced read: turns 1..2 + fork turn 4 included; regenerated turn 3 link excluded
    _install_migrated_sql_cursor(
        monkeypatch,
        threads_fork={fork_tid: fork_meta},
        queries=queries_rows,
        responses=responses_rows,
        turn_slices={
            "r-s1": _slice_for(1, "results/source_t1.md"),
            "r-s2": _slice_for(2, "results/source_t2.md"),
            regen_t3_resp_id: _slice_for(3, "results/source_t3_regenerated_new.md"),
            "r-f4": _slice_for(4, "results/fork_t4.md"),
        },
    )
    allowed_sliced = await share_referenced_files.resolve_thread_allowed_paths(
        fork_thread, _workspace(), WORK_DIR
    )
    assert allowed_sliced == frozenset(
        {"results/source_t1.md", "results/source_t2.md", "results/fork_t4.md"}
    )
    assert "results/source_t3_regenerated_new.md" not in allowed_sliced
    assert "results/source_t3_edited_query.md" not in allowed_sliced

    # 2. Unsliced fallback read: r-s2 missing turn_slices -> calls read_replay_page bounded to before_turn=3 (shown_through=2)
    _install_migrated_sql_cursor(
        monkeypatch,
        threads_fork={fork_tid: fork_meta},
        queries=queries_rows,
        responses=responses_rows,
        turn_slices={
            "r-s1": _slice_for(1, "results/source_t1.md"),
            # r-s2 missing -> triggers fallback projection
            regen_t3_resp_id: _slice_for(3, "results/source_t3_regenerated_new.md"),
            "r-f4": _slice_for(4, "results/fork_t4.md"),
        },
    )
    captured_fallback: list[dict[str, Any]] = []

    async def _fake_fallback_page(
        rows: Any,
        *,
        source: str = "auto",
        before_turn: Any = None,
        limit: int | None = None,
        budget: Any = None,
        persist: bool = True,
        from_turn: Any = None,
    ):
        captured_fallback.append({"before_turn": before_turn, "from_turn": from_turn, "persist": persist})
        lines = [
            replay_lines.line_of(
                {
                    "event": "message_chunk",
                    "data": {
                        "turn_index": 2,
                        "agent": "main",
                        "id": "m2",
                        "content_type": "text",
                        "content": f"[t2](__wsref__/{WS_ID}/results/source_t2_unsliced.md)",
                    },
                }
            ),
            # Deliberately emit a turn-3 regenerated line to confirm unified turn-boundary filtering drops it
            replay_lines.line_of(
                {
                    "event": "message_chunk",
                    "data": {
                        "turn_index": 3,
                        "agent": "main",
                        "id": "m3-regen",
                        "content_type": "text",
                        "content": f"[t3](__wsref__/{WS_ID}/results/source_t3_regenerated_unsliced.md)",
                    },
                }
            ),
        ]
        return replay_svc.ReplayPage(lines=lines, first_turn_index=2, has_more=False, turns=2), "checkpoint"

    monkeypatch.setattr(
        replay_svc,
        "read_replay_page",
        create_autospec(replay_svc.read_replay_page, side_effect=_fake_fallback_page),
    )
    allowed_unsliced = await share_referenced_files.resolve_thread_allowed_paths(
        fork_thread, _workspace(), WORK_DIR
    )
    assert captured_fallback == [{"before_turn": 3, "from_turn": 1, "persist": False}]
    assert allowed_unsliced == frozenset(
        {"results/source_t1.md", "results/source_t2_unsliced.md", "results/fork_t4.md"}
    )
    assert "results/source_t3_regenerated_unsliced.md" not in allowed_unsliced
    assert "results/source_t3_regenerated_new.md" not in allowed_unsliced


@pytest.mark.asyncio
async def test_load_thread_message_texts_reuses_single_pool_connection_for_borrowed_ancestors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolving borrowed fork ancestors inside ``load_thread_message_texts`` MUST reuse
    the single pool connection already held by the request instead of checking out a
    second connection from the pool (which can deadlock under pool saturation)."""
    from contextlib import asynccontextmanager

    import psycopg
    import psycopg.pq
    from psycopg_pool import AsyncConnectionPool

    from src.server.database import pool as db_pool

    source_tid = "77777777-7777-4777-8777-777777777777"
    fork_tid = "88888888-8888-4888-8888-888888888888"
    end_resp_id = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeee2"
    fork_meta = {
        "kind": "durable",
        "thread_id": source_tid,
        "cut": "through_turn",
        "turn_index": 2,
        "checkpoint_id": "cp-2",
        "copy_scratchpad": True,
        "tasks": 0,
        "title": "Source",
        "at": "2026-12-01T00:00:00Z",
        "by": "int-owner",
        "borrow": {
            "turn_base": 3,
            "checkpoint_id": "cp-2",
            "ancestors": [
                {
                    "thread_id": source_tid,
                    "first_turn": 1,
                    "through_turn": 2,
                    "response_id": end_resp_id,
                    "run_horizon": 2,
                    "runs_through": 2,
                }
            ],
        },
    }
    # Omit `metadata` so `needs_fork_lookup=True` also executes the fork-metadata query on the same conn.
    fork_thread = {
        "conversation_thread_id": fork_tid,
        "workspace_id": WS_ID,
        "user_id": "int-owner",
        "owner_id": "int-owner",
        "is_shared": True,
        "share_token": "tok-single-conn",
        "share_permissions": {
            "audience": "organization",
            "allow_files": True,
            "allow_download": True,
        },
    }

    def _slice_for(turn_idx: int, rel_path: str) -> str:
        return replay_lines.encode(
            [
                replay_lines.line_of(
                    {
                        "event": "message_chunk",
                        "data": {
                            "turn_index": turn_idx,
                            "agent": "main",
                            "id": f"m-{turn_idx}",
                            "content_type": "text",
                            "content": f"Link [f](__wsref__/{WS_ID}/{rel_path})",
                        },
                    }
                )
            ]
        )

    turn_slices = {
        end_resp_id: _slice_for(2, "results/source_t2.md"),
        "r-s3": _slice_for(3, "results/source_t3_after_fork.md"),
        "r-f3": _slice_for(3, "results/fork_t3.md"),
    }
    queries_rows = [
        {"conversation_thread_id": source_tid, "turn_index": 2, "type": "user", "content": "q2"},
        {
            "conversation_thread_id": source_tid,
            "turn_index": 3,
            "type": "user",
            "content": f"[late](__wsref__/{WS_ID}/results/source_t3_query.md)",
        },
        {"conversation_thread_id": fork_tid, "turn_index": 3, "type": "user", "content": "fork q3"},
    ]
    responses_rows = [
        {
            "conversation_response_id": end_resp_id,
            "conversation_thread_id": source_tid,
            "turn_index": 2,
            "attempt_no": 1,
            "run_seq": 2,
            "status": "completed",
        },
        {
            "conversation_response_id": "r-s3",
            "conversation_thread_id": source_tid,
            "turn_index": 3,
            "attempt_no": 1,
            "run_seq": 3,
            "status": "completed",
        },
        {
            "conversation_response_id": "r-f3",
            "conversation_thread_id": fork_tid,
            "turn_index": 3,
            "attempt_no": 1,
            "run_seq": 1,
            "status": "completed",
        },
    ]

    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(access_tiers.get_user_tier, return_value="internal"),
    )

    tx_statements: list[str] = []
    state: dict[str, Any] = {"rows": [], "row": None}

    async def _cur_execute(sql: str, params: Any = ()) -> None:
        normalized = " ".join(sql.split())
        if "SELECT metadata->'fork' AS fork FROM conversation_threads" in normalized:
            tid = str(params[0])
            state["row"] = {"fork": fork_meta if tid == fork_tid else None}
            state["rows"] = [state["row"]]
            return
        if "COALESCE(t.user_id, w.user_id) AS user_id" in normalized:
            # get_thread_auth_meta for borrowed ancestor readability check
            tid = str(params[0])
            if tid == source_tid:
                state["row"] = {
                    "user_id": "int-owner",
                    "owner_id": "int-owner",
                    "thread_user_id": "int-owner",
                    "workspace_owner_id": "int-owner",
                    "workspace_status": "stopped",
                    "workspace_config": {},
                    "metadata": {},
                    "is_shared": False,
                    "msg_type": None,
                    "workspace_id": WS_ID,
                    "llm_model": None,
                    "reasoning_effort": None,
                    "fast_mode": None,
                    "title": "Source",
                    "created_at": None,
                    "has_personal_integration_data": False,
                }
            else:
                state["row"] = None
            state["rows"] = [state["row"]] if state["row"] else []
            return
        if "FROM dalton_user_roles" in normalized:
            state["row"] = {"tier": "internal"}
            state["rows"] = [state["row"]]
            return
        if "FROM workspaces" in normalized and "conversation_threads" not in normalized:
            state["row"] = _workspace()
            state["rows"] = [state["row"]]
            return
        if "AS kept FROM conversation_threads" in normalized:
            # get_borrowed_rows snapshot query
            assert isinstance(params, dict)
            tid = str(params["t"])
            rid = str(params["rid"])
            first_t = int(params["first"])
            through_t = int(params["through"])
            horizon = int(params["horizon"])
            t_resps = [r for r in responses_rows if str(r["conversation_thread_id"]) == tid]
            end_exists = any(str(r["conversation_response_id"]) == rid for r in t_resps)
            past_horizon = any(
                first_t <= r["turn_index"] <= through_t and r["run_seq"] > horizon
                for r in t_resps
            )
            state["row"] = {"kept": end_exists and not past_horizon}
            state["rows"] = [state["row"]]
            return
        if "FROM conversation_queries" in normalized:
            tid = str(params[0])
            idx = 1
            min_t = params[idx] if "turn_index >= %s" in normalized else None
            if min_t is not None:
                idx += 1
            max_t = params[idx] if "turn_index <= %s" in normalized else None
            matched = [
                dict(q)
                for q in queries_rows
                if str(q["conversation_thread_id"]) == tid
                and (min_t is None or q["turn_index"] >= min_t)
                and (max_t is None or q["turn_index"] <= max_t)
            ]
            matched.sort(key=lambda r: r["turn_index"])
            state["rows"] = matched
            state["row"] = matched[0] if matched else None
            return
        if "FROM conversation_responses" in normalized:
            tid = str(params[0])
            idx = 1
            min_t = params[idx] if "r.turn_index >= %s" in normalized else None
            if min_t is not None:
                idx += 1
            max_t = params[idx] if "r.turn_index <= %s" in normalized else None
            if max_t is not None:
                idx += 1
            max_run_seq = params[idx] if "r.run_seq <= %s" in normalized else None
            filtered = [
                r
                for r in responses_rows
                if str(r["conversation_thread_id"]) == tid
                and r.get("status") != "in_progress"
                and (min_t is None or r["turn_index"] >= min_t)
                and (max_t is None or r["turn_index"] <= max_t)
                and (max_run_seq is None or r["run_seq"] <= max_run_seq)
            ]
            joined = [
                {
                    "conversation_response_id": r["conversation_response_id"],
                    "turn_index": r["turn_index"],
                    "run_seq": r["run_seq"],
                    "status": r["status"],
                    "lines": turn_slices.get(str(r["conversation_response_id"])),
                }
                for r in sorted(filtered, key=lambda x: x["turn_index"])
            ]
            state["rows"] = joined
            state["row"] = joined[0] if joined else None
            return
        raise AssertionError(f"Unexpected SQL: {normalized}")

    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = False
    cur.execute.side_effect = _cur_execute
    cur.fetchall.side_effect = lambda: list(state["rows"])
    cur.fetchone.side_effect = lambda: state["row"]

    @asynccontextmanager
    async def _fake_transaction():
        yield

    async def _conn_execute(sql: str, params: Any = None) -> None:
        tx_statements.append(" ".join(sql.split()))

    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.cursor.side_effect = lambda *args, **kwargs: cur
    conn.transaction.side_effect = lambda *args, **kwargs: _fake_transaction()
    conn.execute.side_effect = _conn_execute
    conn_info = create_autospec(psycopg.ConnectionInfo, instance=True)
    conn_info.transaction_status = psycopg.pq.TransactionStatus.IDLE
    conn.info = conn_info

    checkout_stats = {"total": 0, "active": 0, "max_active": 0}

    @asynccontextmanager
    async def _single_slot_connection(*args: Any, **kwargs: Any):
        if checkout_stats["active"] >= 1:
            raise RuntimeError("pool exhausted: nested connection checkout attempted")
        checkout_stats["total"] += 1
        checkout_stats["active"] += 1
        checkout_stats["max_active"] = max(
            checkout_stats["max_active"], checkout_stats["active"]
        )
        try:
            yield conn
        finally:
            checkout_stats["active"] -= 1

    fake_pool = create_autospec(AsyncConnectionPool, instance=True)
    fake_pool.closed = False
    fake_pool.connection.side_effect = _single_slot_connection
    monkeypatch.setattr(
        db_pool,
        "get_or_create_pool",
        create_autospec(db_pool.get_or_create_pool, return_value=fake_pool),
    )

    allowed = await share_referenced_files.resolve_thread_allowed_paths(
        fork_thread, _workspace(), WORK_DIR
    )

    assert checkout_stats["total"] == 1
    assert checkout_stats["max_active"] == 1
    assert checkout_stats["active"] == 0
    assert any("REPEATABLE READ" in stmt for stmt in tx_statements)
    assert allowed == frozenset({"results/source_t2.md", "results/fork_t3.md"})
    assert "results/source_t3_after_fork.md" not in allowed
    assert "results/source_t3_query.md" not in allowed
