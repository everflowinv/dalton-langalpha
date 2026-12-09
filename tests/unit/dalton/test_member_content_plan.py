"""Unit tests for member-removal step 4a: the content plan's parsing, dedupe and reference check.

No database: the SQL readers are replaced with ``create_autospec`` doubles.
The real-database acceptance lives in
``tests/integration/dalton/test_member_content_plan_db.py``.
"""

from __future__ import annotations

import json
from unittest.mock import create_autospec

import pytest

import src.dalton.services.member_content_purge as mcp
from harness.agent.wire import store_label
from src.dalton import storage_refs
from src.dalton.database import member_content_sql as sql
from src.dalton.services.member_content_purge import (
    BUCKET_ASR,
    BUCKET_CHAT_UPLOAD,
    BUCKET_MAIN,
    Candidate,
    ContentPlan,
    LiveReferences,
    unreferenced_candidates,
)
from src.dalton.storage_refs import AttachmentRef
from src.server.services.history.replay import lines as replay_lines

ENV: dict[str, str] = {}


def test_attachment_refs_reads_keys_and_upload_ids() -> None:
    atts = [
        {"object_key": "private-media/attachments/a1/doc.pdf"},
        {"url": "/attachments/a2/x.png"},
        {"upload_id": "up-1", "name": "big.zip"},
        {"name": "inline only"},
        "not-a-dict",
    ]
    refs = storage_refs.attachment_refs(atts, env=ENV)
    assert refs == [
        AttachmentRef("private-media/attachments/a1/doc.pdf", None),
        AttachmentRef("attachments/a2/x.png", None),
        AttachmentRef(None, "up-1"),
    ]
    assert storage_refs.attachment_refs(json.dumps(atts), env=ENV) == refs
    assert storage_refs.attachment_refs(None, env=ENV) == []


def test_steering_attachments_from_turn_slice_lines_and_archive() -> None:
    steer = {
        "event": "steering_delivered",
        "data": {
            "messages": [
                {
                    "attachments": [{"upload_id": "up-steer"}],
                    "metadata": {"attachments": [{"object_key": "attachments/s1/a.txt"}]},
                }
            ]
        },
    }
    other = {"event": "message_chunk", "data": {"content": "steering_delivered"}}
    text = replay_lines.encode([replay_lines.line_of(steer), replay_lines.line_of(other)])

    lists = storage_refs.steering_attachment_lists(storage_refs._steering_items_from_lines(text))
    assert lists == [[{"upload_id": "up-steer"}], [{"object_key": "attachments/s1/a.txt"}]]

    facts = {"archive": [steer, other]}
    assert (
        storage_refs.steering_attachment_lists(
            storage_refs._steering_items_from_replay_facts(json.dumps(facts))
        )
        == lists
    )
    assert storage_refs._steering_items_from_lines("no steering here") == []


def test_ready_chart_snapshot_keys_skips_pending_and_failed() -> None:
    snaps = [
        {"status": "ready", "snapshot_key": "/snap/a.png", "layer_id": "L1"},
        {"status": "pending", "snapshot_key": "snap/b.png"},
        {"status": "failed", "snapshot_key": "snap/c.png"},
        {"status": "ready", "snapshot_key": ""},
    ]
    assert storage_refs.ready_chart_snapshot_keys(snaps) == ([("L1", "snap/a.png")], 1)


def test_keep_prefix_excludes_kept_workspace_namespace_only() -> None:
    label = store_label("u.1")
    assert mcp._keep_prefix(f"{label}.workspaces.w1.memory", label, ["w1"])
    assert not mcp._keep_prefix(f"{label}.workspaces.w10.memory", label, ["w1"])
    assert not mcp._keep_prefix(f"{label}.memory", label, ["w1"])


def test_reference_check_matches_key_without_private_prefix_or_by_upload_id() -> None:
    plan = ContentPlan(
        user_id="u1",
        candidates=[
            Candidate("attachment", BUCKET_MAIN, "private-media/attachments/a/x", "a"),
            Candidate("attachment", BUCKET_MAIN, "private-media/attachments/b/y", "b"),
            Candidate("chat_upload", BUCKET_CHAT_UPLOAD, "private-media/chat-uploads/w/u1/f", "u1", "u1"),
            Candidate("chat_upload", BUCKET_CHAT_UPLOAD, "private-media/chat-uploads/w/u2/f", "u2", "u2"),
            Candidate("transcription", BUCKET_ASR, "t/src.m4a", "j1"),
        ],
    )
    refs = LiveReferences()
    refs.add(BUCKET_MAIN, "attachments/a/x")
    refs.upload_ids.add("u1")
    # Same key in another bucket does not count.
    refs.add(BUCKET_MAIN, "t/src.m4a")
    left = unreferenced_candidates(plan, refs)
    assert [c.row for c in left] == ["b", "u2", "j1"]


def test_plan_round_trips_through_dict() -> None:
    plan = ContentPlan(
        user_id="u1",
        delete_thread_ids=["t1"],
        candidates=[Candidate("memo", BUCKET_MAIN, "memos/k", "p:k")],
    )
    data = json.loads(json.dumps(plan.to_dict()))
    assert ContentPlan.from_dict(data) == plan


@pytest.mark.asyncio
async def test_compute_plan_dedupes_history_against_rows_and_freezes_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid = "user-1"
    label = store_label(uid)
    conn = object()

    def stub(module, name, value):
        monkeypatch.setattr(module, name, create_autospec(getattr(module, name), return_value=value))

    stub(sql, "select_member_workspaces", (["wk"], ["wd", "home"]))
    stub(sql, "select_member_threads", ["t1"])
    stub(
        sql,
        "select_store_prefixes",
        [f"{label}.memory", f"{label}.memos", f"{label}.workspaces.wk.memory", f"{label}.workspaces.wd.memory"],
    )
    stub(sql, "select_member_computers", ["c1"])
    stub(sql, "select_personal_drive_spaces", ["s1"])
    stub(sql, "select_personal_automations", ["a1"])
    stub(sql, "select_upload_keys_by_id", [("up-h", "private-media/chat-uploads/w/up-h/f")])
    stub(mcp, "user_chat_attachment_keys", [("att1", "private-media/attachments/att1/doc.pdf")])
    stub(mcp, "user_chat_upload_keys", [("up-own", "private-media/chat-uploads/w/up-own/f")])
    stub(mcp, "user_transcription_keys", [("j1", "asr/src"), ("j1", "asr/res.json")])
    stub(
        mcp,
        "thread_attachment_refs",
        {
            AttachmentRef("attachments/att1/doc.pdf", None),
            AttachmentRef("private-media/attachments/gone/old.png", None),
            AttachmentRef(None, "up-h"),
        },
    )
    stub(mcp, "thread_chart_snapshot_keys", [("r1:L", "snap/a.png")])
    stub(mcp, "memo_binary_keys", [(f"{label}.memos:m1", "memos/blob")])

    plan = await mcp.compute_content_plan(conn, uid)

    assert plan.keep_workspace_ids == ["wk"]
    assert plan.delete_workspace_ids == ["wd", "home"]
    assert plan.delete_thread_ids == ["t1"]
    assert plan.store_prefixes == [
        f"{label}.memory",
        f"{label}.memos",
        f"{label}.workspaces.wd.memory",
    ]
    assert plan.computer_ids == ["c1"]
    assert plan.drive_space_ids == ["s1"]
    assert plan.automation_ids == ["a1"]
    got = {(c.role, c.key, c.row, c.upload_id) for c in plan.candidates}
    assert got == {
        # The row's copy wins over the history copy of the same key.
        ("attachment", "private-media/attachments/att1/doc.pdf", "att1", None),
        ("attachment", "private-media/attachments/gone/old.png", None, None),
        ("chat_upload", "private-media/chat-uploads/w/up-own/f", "up-own", "up-own"),
        ("chat_upload", "private-media/chat-uploads/w/up-h/f", "up-h", "up-h"),
        ("transcription", "asr/src", "j1", None),
        ("transcription", "asr/res.json", "j1", None),
        ("chart_snapshot", "snap/a.png", "r1:L", None),
        ("memo", "memos/blob", f"{label}.memos:m1", None),
    }
    sql.select_member_threads.assert_awaited_once_with(
        conn, uid, ["wk"], personal_integration_only=False
    )


class _FakeConn:
    """Just enough of a connection for the storage step's read-only snapshot."""

    async def execute(self, sql_text: str) -> None:
        return None

    def transaction(self) -> _FakeConn:
        return self

    async def __aenter__(self) -> _FakeConn:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


@pytest.mark.asyncio
async def test_rows_sharing_one_object_are_all_deleted_and_the_object_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid = "user-1"

    def stub(module, name, value):
        monkeypatch.setattr(module, name, create_autospec(getattr(module, name), return_value=value))

    stub(sql, "select_member_workspaces", ([], ["wd"]))
    stub(sql, "select_member_threads", ["t1"])
    stub(sql, "select_store_prefixes", [])
    stub(sql, "select_member_computers", [])
    stub(sql, "select_personal_drive_spaces", [])
    stub(sql, "select_personal_automations", [])
    stub(sql, "select_upload_keys_by_id", [])
    stub(mcp, "user_chat_attachment_keys", [])
    stub(mcp, "user_chat_upload_keys", [])
    # Two transcription jobs on the same source audio, each with its own result.
    stub(
        mcp,
        "user_transcription_keys",
        [("j1", "asr/shared.m4a"), ("j1", "asr/j1.json"), ("j2", "asr/shared.m4a"), ("j2", "asr/j2.json")],
    )
    stub(mcp, "thread_attachment_refs", set())
    stub(mcp, "thread_chart_snapshot_keys", [])
    stub(mcp, "memo_binary_keys", [])

    plan = await mcp.compute_content_plan(object(), uid)
    shared = sorted(c.row for c in plan.candidates if c.key == "asr/shared.m4a")
    assert shared == ["j1", "j2"]

    deleted: list[str] = []

    def _delete(key: str) -> bool:
        deleted.append(key)
        return True

    stub(mcp, "find_live_references", LiveReferences())
    monkeypatch.setattr(
        mcp, "get_db_connection", create_autospec(mcp.get_db_connection, return_value=_FakeConn())
    )
    monkeypatch.setattr(
        mcp, "_bucket_deleter", create_autospec(mcp._bucket_deleter, return_value=_delete)
    )

    async def _renew() -> None:
        return None

    rows, stats = await mcp.delete_unreferenced_objects(plan, renew=_renew)

    assert sorted(deleted) == ["asr/j1.json", "asr/j2.json", "asr/shared.m4a"]
    assert sorted(rows["transcription"]) == ["j1", "j2"]
    assert stats == {"candidates": 3, "deleted": 3, "kept": 0}
