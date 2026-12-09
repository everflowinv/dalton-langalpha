"""Real PostgreSQL acceptance for member-removal step 4a (design §11.5, the 4a row).

Seeds one member with their own workspace, Home, a workspace holding a
publication, private and shared threads in a shared workspace (whose
``t.user_id`` is the member, the holder or null), a colleague's thread in
the member's workspace, attachments (one whose row is gone, history only),
large uploads, transcriptions and a former memo, then checks the frozen
plan and the reference check. Read-only: the plan code never writes.
"""

from __future__ import annotations

import json
import uuid

import psycopg
import pytest
from psycopg.rows import dict_row

from harness.agent.wire import store_label
from src.dalton.services.member_content_purge import (
    BUCKET_ASR,
    BUCKET_CHAT_UPLOAD,
    BUCKET_MAIN,
    compute_content_plan,
    find_live_references,
    unreferenced_candidates,
)
from src.server.database.home_workspace import get_home_workspace_id
from src.server.services.history.replay import lines as replay_lines

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _u() -> str:
    return str(uuid.uuid4())


_thread_index = iter(range(1, 1_000_000))


async def _thread(cur, tid, ws, *, user_id, created_by=None, shared=False, personal=False):
    await cur.execute(
        """
        INSERT INTO conversation_threads (
            conversation_thread_id, workspace_id, current_status, thread_index,
            title, user_id, created_by, workspace_shared_at, has_personal_integration_data
        )
        VALUES (%s::uuid, %s::uuid, 'completed', %s, 't', %s, %s,
                CASE WHEN %s THEN NOW() END, %s)
        """,
        (tid, ws, next(_thread_index), user_id, created_by, shared, personal),
    )


async def _query(cur, tid, attachments):
    await cur.execute(
        """
        INSERT INTO conversation_queries (conversation_thread_id, turn_index, content, type, metadata, created_at)
        VALUES (%s::uuid, 0, 'q', 'initial', %s::jsonb, NOW())
        """,
        (tid, json.dumps({"attachments": attachments})),
    )


async def _response(cur, tid, *, metadata=None, replay_facts=None) -> str:
    rid = _u()
    await cur.execute(
        """
        INSERT INTO conversation_responses (
            conversation_response_id, conversation_thread_id, turn_index, status,
            metadata, replay_facts, created_at
        )
        VALUES (%s::uuid, %s::uuid, 0, 'in_progress', %s::jsonb, %s::jsonb, NOW())
        """,
        (
            rid,
            tid,
            json.dumps(metadata or {}),
            json.dumps(replay_facts) if replay_facts is not None else None,
        ),
    )
    return rid


def _steer(attachments) -> dict:
    return {"event": "steering_delivered", "data": {"messages": [{"attachments": attachments}]}}


async def test_content_plan_and_reference_check(test_db_uri: str, dalton_schema) -> None:
    _ = dalton_schema
    uid, colleague, admin = f"m-{_u()}", f"c-{_u()}", f"a-{_u()}"
    holder = f"shared-{_u()}"
    label = store_label(uid)
    ws_own, ws_pub, ws_coll, ws_shared = _u(), _u(), _u(), _u()
    home = get_home_workspace_id(uid)
    t_own, t_pub, t_pub_pi, t_coll_in_own, t_in_coll = _u(), _u(), _u(), _u(), _u()
    t_sh_member, t_sh_holder, t_sh_null, t_sh_shared, t_sh_coll = _u(), _u(), _u(), _u(), _u()
    comp = _u()
    att_private, att_kept = _u(), _u()
    key_private = f"private-media/attachments/{att_private}/a.pdf"
    key_kept = f"private-media/attachments/{att_kept}/b.pdf"
    key_history_only = f"private-media/attachments/{_u()}/gone.png"
    key_archive_kept = f"private-media/attachments/{_u()}/old.png"
    up_private, up_kept, up_recv, up_ckpt = _u(), _u(), _u(), _u()
    upkey_private = f"private-media/chat-uploads/{home}/{up_private}/p.zip"
    upkey_kept = f"private-media/chat-uploads/{home}/{up_kept}/k.zip"
    upkey_recv = f"private-media/chat-uploads/{ws_coll}/{up_recv}/r.zip"
    upkey_ckpt = f"private-media/chat-uploads/{ws_shared}/{up_ckpt}/c.zip"
    job_private, job_kept, job_ws = f"job-{_u()}", f"job-{_u()}", f"job-{_u()}"
    snap_key = f"private-media/channel-snapshots/{_u()}.png"
    memo_key = f"memos/{_u()}"
    auto_kept, auto_del = _u(), _u()
    space = _u()
    pr_id = _u()

    conn = await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True, row_factory=dict_row)
    try:
        async with conn.transaction(), conn.cursor() as cur:
            for u in (uid, colleague, admin):
                await cur.execute("INSERT INTO users (user_id) VALUES (%s)", (u,))
            await cur.execute(
                "INSERT INTO users (user_id, auth_provider) VALUES (%s, 'shared_workspace')", (holder,)
            )
            for ws, owner in (
                (ws_own, uid), (home, uid), (ws_pub, uid), (ws_coll, colleague), (ws_shared, holder),
            ):
                await cur.execute(
                    "INSERT INTO workspaces (workspace_id, user_id, name, status) "
                    "VALUES (%s::uuid, %s, %s, 'stopped')",
                    (ws, owner, f"ws-{ws[:8]}"),
                )
            await cur.execute(
                "INSERT INTO shared_workspaces (workspace_id, holder_id, org_id, created_by) "
                "VALUES (%s::uuid, %s, 'org', %s)",
                (ws_shared, holder, admin),
            )
            await cur.execute(
                """
                INSERT INTO dalton_publish_requests (
                    publish_request_id, user_id, workspace_id, conversation_thread_id, tool_call_id,
                    ticker, kind, title, slug, draft_path, bundle_sha256, status
                )
                VALUES (%s::uuid, %s, %s::uuid, %s::uuid, 'tc', 'NVDA', 'topic', 'T', 'note-one',
                        'drafts/a.md', %s, 'published')
                """,
                (pr_id, uid, ws_pub, t_pub, "0" * 64),
            )
            await cur.execute(
                """
                INSERT INTO dalton_publications (
                    publish_request_id, user_id, workspace_id, ticker, kind, title,
                    bundle_sha256, approver_user_id
                )
                VALUES (%s::uuid, %s, %s::uuid, 'NVDA', 'topic', 'T', %s, %s)
                """,
                (pr_id, uid, ws_pub, "0" * 64, admin),
            )
            await cur.execute(
                "INSERT INTO computers (computer_id, user_id, name, kind, status, is_primary) "
                "VALUES (%s::uuid, %s, 'Cloud', 'daytona', 'stopped', TRUE)",
                (comp, uid),
            )

            await _thread(cur, t_own, ws_own, user_id=uid)
            await _thread(cur, t_pub, ws_pub, user_id=uid)
            await _thread(cur, t_pub_pi, ws_pub, user_id=uid, personal=True)
            await _thread(cur, t_coll_in_own, ws_own, user_id=colleague)
            await _thread(cur, t_in_coll, ws_coll, user_id=uid)
            await _thread(cur, t_sh_member, ws_shared, user_id=uid, created_by=uid)
            await _thread(cur, t_sh_holder, ws_shared, user_id=holder, created_by=uid)
            await _thread(cur, t_sh_null, ws_shared, user_id=None, created_by=uid)
            # Shared by the member, who is no longer on the workspace's member list.
            await _thread(cur, t_sh_shared, ws_shared, user_id=uid, created_by=uid, shared=True)
            await _thread(cur, t_sh_coll, ws_shared, user_id=colleague, created_by=colleague)

            for aid, key in ((att_private, key_private), (att_kept, key_kept)):
                await cur.execute(
                    """
                    INSERT INTO chat_attachments (
                        attachment_id, user_id, name, mime_type, size, mode, object_key, state, expires_at
                    )
                    VALUES (%s::uuid, %s, 'f', 'application/pdf', 1, 'relay', %s, 'ready', NOW() + INTERVAL '1 day')
                    """,
                    (aid, uid, key),
                )
            for up, ws, key, used in (
                (up_private, home, upkey_private, True),
                (up_kept, home, upkey_kept, True),
                # Received in a colleague's workspace, which survives: cold recovery reads it there.
                (up_recv, ws_coll, upkey_recv, True),
                # In a workspace with surviving threads, named by no history row
                # (as if steered in and kept only in a checkpoint).
                (up_ckpt, ws_shared, upkey_ckpt, False),
            ):
                await cur.execute(
                    """
                    INSERT INTO dalton_chat_file_uploads (
                        upload_id, user_id, workspace_id, filename, safe_filename,
                        size_bytes, part_size, part_count, object_key, store_upload_id, state, used_at
                    )
                    VALUES (%s, %s, %s, 'f', 'f', 1, 1, 1, %s, 's', 'ready', CASE WHEN %s THEN NOW() END)
                    """,
                    (up, uid, ws, key, used),
                )
            for job, ws, tid in (
                (job_private, ws_own, t_own),
                (job_kept, ws_own, t_sh_shared),
                # Its thread is deleted, its workspace (a colleague's) survives. The
                # workspace id is stored upper-case, as the create endpoint accepts it.
                (job_ws, str(ws_coll).upper(), t_in_coll),
            ):
                await cur.execute(
                    """
                    INSERT INTO dalton_transcription_jobs (
                        job_id, created_by_user_id, workspace_id, thread_id,
                        source_object_key, source_size_bytes, source_sha256,
                        status, stage, result_object_key, idempotency_key
                    )
                    VALUES (%s, %s, %s, %s, %s, 1, %s, 'succeeded', 'done', %s, %s)
                    """,
                    (job, uid, ws, tid, f"asr/{job}/src.m4a", "a" * 64, f"asr/{job}/res.json", f"i-{job}"),
                )

            # The member's own thread: the private attachment, a key whose row is gone,
            # the private large upload, and a chart snapshot.
            await _query(
                cur,
                t_own,
                [
                    {"object_key": key_private},
                    {"object_key": key_history_only},
                    {"object_key": key_archive_kept},
                    {"upload_id": up_private},
                ],
            )
            await _query(cur, t_in_coll, [{"upload_id": up_recv}])
            await _response(
                cur,
                t_own,
                metadata={"chart_snapshots": [{"status": "ready", "snapshot_key": snap_key, "layer_id": "L"}]},
            )
            # A shared thread keeps the second attachment.
            await _query(cur, t_sh_shared, [{"url": f"/{key_kept}"}])
            # A colleague's thread in the member's workspace had the kept upload steered in;
            # it lives only in the turn slice's replay lines.
            rid = await _response(cur, t_coll_in_own)
            await cur.execute(
                """
                INSERT INTO turn_slices (
                    conversation_response_id, conversation_thread_id, input_checkpoint_id,
                    tail_checkpoint_id, slice_key, slice_codec, slice, lines_key, lines
                )
                VALUES (%s::uuid, %s::uuid, 'in', 'tail', 'k', 'none', ''::bytea, 'lk', %s)
                """,
                (rid, t_coll_in_own, replay_lines.encode([replay_lines.line_of(_steer([{"upload_id": up_kept}]))])),
            )
            # And the archived replay of the publication workspace's thread names another history-only key.
            await _response(cur, t_pub, replay_facts={"archive": [_steer([{"object_key": key_archive_kept}])]})

            for prefix, key, value in (
                (f"{label}.memory", "m.md", {"content": "x"}),
                (f"{label}.workspaces.{store_label(ws_pub)}.memory", "m.md", {"content": "x"}),
                (f"{label}.workspaces.{store_label(ws_own)}.memory", "m.md", {"content": "x"}),
                (f"{label}.memos", "memo1", {"binary_ref": {"key": memo_key}}),
            ):
                await cur.execute(
                    "INSERT INTO store (prefix, key, value) VALUES (%s, %s, %s::jsonb)",
                    (prefix, key, json.dumps(value)),
                )
            for aid, ws, scope in ((auto_kept, ws_pub, "personal"), (auto_del, None, "personal")):
                await cur.execute(
                    """
                    INSERT INTO automations (
                        automation_id, user_id, name, trigger_type, cron_expression,
                        instruction, scope, status, workspace_id
                    )
                    VALUES (%s::uuid, %s, %s, 'cron', '0 8 * * *', 'x', %s, 'paused', %s::uuid)
                    """,
                    (aid, uid, f"a-{aid[:8]}", scope, ws),
                )
            await cur.execute(
                "INSERT INTO drive_spaces (space_id, kind, user_id) VALUES (%s::uuid, 'personal', %s)",
                (space, uid),
            )

        async with conn.transaction():
            await conn.execute("SET TRANSACTION READ ONLY")
            plan = await compute_content_plan(conn, uid)
            refs = await find_live_references(conn, plan)

        assert plan.keep_workspace_ids == [ws_pub]
        assert sorted(plan.delete_workspace_ids) == sorted([ws_own, home])
        assert sorted(plan.delete_thread_ids) == sorted(
            [t_own, t_in_coll, t_sh_member, t_sh_holder, t_sh_null]
        )
        # The kept workspace stays whole, its personal-integration thread too.
        for kept in (t_pub, t_pub_pi, t_coll_in_own, t_sh_shared, t_sh_coll):
            assert kept not in plan.delete_thread_ids
        assert plan.computer_ids == [comp]
        assert sorted(plan.store_prefixes) == sorted(
            [f"{label}.memory", f"{label}.memos", f"{label}.workspaces.{store_label(ws_own)}.memory"]
        )
        assert plan.automation_ids == [auto_del]
        assert plan.drive_space_ids == [space]

        by_key = {(c.bucket, c.key): c for c in plan.candidates}
        assert by_key[(BUCKET_MAIN, key_private)].row == att_private
        assert by_key[(BUCKET_MAIN, key_kept)].row == att_kept
        assert by_key[(BUCKET_MAIN, key_history_only)].row is None
        assert by_key[(BUCKET_MAIN, key_archive_kept)].row is None
        assert by_key[(BUCKET_CHAT_UPLOAD, upkey_private)].upload_id == up_private
        assert by_key[(BUCKET_CHAT_UPLOAD, upkey_kept)].upload_id == up_kept
        assert (BUCKET_CHAT_UPLOAD, snap_key) in by_key
        assert by_key[(BUCKET_CHAT_UPLOAD, upkey_recv)].upload_id == up_recv
        assert by_key[(BUCKET_CHAT_UPLOAD, upkey_ckpt)].upload_id == up_ckpt
        for job in (job_private, job_kept, job_ws):
            assert by_key[(BUCKET_ASR, f"asr/{job}/src.m4a")].row == job
            assert by_key[(BUCKET_ASR, f"asr/{job}/res.json")].row == job
        assert by_key[(BUCKET_MAIN, memo_key)].role == "memo"

        free = {(c.bucket, c.key) for c in unreferenced_candidates(plan, refs)}
        assert free == {
            (BUCKET_MAIN, key_private),
            (BUCKET_MAIN, key_history_only),
            (BUCKET_CHAT_UPLOAD, upkey_private),
            (BUCKET_CHAT_UPLOAD, snap_key),
            (BUCKET_ASR, f"asr/{job_private}/src.m4a"),
            (BUCKET_ASR, f"asr/{job_private}/res.json"),
            (BUCKET_MAIN, memo_key),
        }
        # Held: by a shared thread, by a steered message in a colleague's thread
        # (upload id only), by the kept workspace's archived replay, by a job
        # bound to a surviving thread.
        assert (BUCKET_MAIN, key_kept) not in free
        assert (BUCKET_CHAT_UPLOAD, upkey_kept) not in free
        assert (BUCKET_MAIN, key_archive_kept) not in free
        assert (BUCKET_ASR, f"asr/{job_kept}/res.json") not in free
        # Held by workspace: a received upload in a surviving workspace, an upload in a
        # workspace with surviving threads, a job whose workspace survives its thread.
        assert (BUCKET_CHAT_UPLOAD, upkey_recv) not in free
        assert (BUCKET_CHAT_UPLOAD, upkey_ckpt) not in free
        assert (BUCKET_ASR, f"asr/{job_ws}/src.m4a") not in free
        assert (BUCKET_ASR, f"asr/{job_ws}/res.json") not in free

        # The transfer plan deletes only the personal-integration thread.
        async with conn.transaction():
            transfer_plan = await compute_content_plan(conn, uid, transfer=True)
        assert transfer_plan.delete_thread_ids == [t_pub_pi]
        # The personal Drive space waits for the Drive handover.
        assert transfer_plan.drive_space_ids == []
    finally:
        async with conn.transaction(), conn.cursor() as cur:
            await cur.execute("DELETE FROM store WHERE prefix = %s OR prefix LIKE %s", (label, f"{label}.%"))
            await cur.execute(
                "DELETE FROM conversation_threads WHERE workspace_id = ANY(%s::uuid[])",
                ([ws_own, home, ws_pub, ws_coll, ws_shared],),
            )
            await cur.execute("DELETE FROM chat_attachments WHERE user_id = %s", (uid,))
            await cur.execute("DELETE FROM dalton_chat_file_uploads WHERE user_id = %s", (uid,))
            await cur.execute("DELETE FROM dalton_transcription_jobs WHERE created_by_user_id = %s", (uid,))
            await cur.execute("DELETE FROM automations WHERE user_id = %s", (uid,))
            await cur.execute("DELETE FROM drive_spaces WHERE space_id = %s::uuid", (space,))
            await cur.execute("DELETE FROM computers WHERE computer_id = %s::uuid", (comp,))
            await cur.execute(
                "DELETE FROM workspaces WHERE workspace_id = ANY(%s::uuid[])",
                ([ws_own, home, ws_pub, ws_coll, ws_shared],),
            )
            # Publications are immutable by trigger; the session teardown truncates them.
            await cur.execute(
                "DELETE FROM users WHERE user_id = ANY(%s::text[])", ([uid, colleague, admin, holder],)
            )
        await conn.close()
