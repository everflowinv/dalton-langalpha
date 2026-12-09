"""A removed member's private content: the frozen delete plan and the reference check (member-removal design §11).

Step 4a is read-only. :func:`compute_content_plan` lists what the purge will
delete, to be frozen into ``summary_json.content_plan`` so every later step
works from the same lists however often it is retried. :func:`find_live_references`
scans everything that survives the plan for object keys and ``upload_id``\\ s
still in use, and :func:`unreferenced_candidates` keeps only the candidates
nothing else holds. :func:`purge_sandboxes` and :func:`delete_plan_threads`
carry out the plan's workspaces, computers and threads (4b-1);
:func:`delete_unreferenced_objects` its objects (4b-2). The expired purge and
the transfer's ``retire_source_user`` (4f) both run them. Both shapes
(Everflow and the core install) run it alike.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from harness.agent.wire import store_label
from src.dalton.database import member_content_sql as sql
from src.dalton.storage_refs import (
    memo_binary_keys,
    thread_attachment_refs,
    thread_chart_snapshot_keys,
    user_chat_attachment_keys,
    user_chat_upload_keys,
    user_transcription_keys,
)
from src.server.database.pool import get_db_connection

BUCKET_MAIN = "main"
BUCKET_CHAT_UPLOAD = "chat_upload"
BUCKET_ASR = "asr"

_PRIVATE_MEDIA = "private-media/"


def _ref_key(key: str) -> str:
    """Compare keys without the ``private-media/`` prefix history URLs may or may not carry."""
    return key.removeprefix(_PRIVATE_MEDIA)


@dataclass(frozen=True)
class Candidate:
    """One object the purge may delete; ``row`` is the plan record holding it, or ``None`` for history alone."""

    role: str  # attachment | chat_upload | transcription | chart_snapshot | memo
    bucket: str  # main | chat_upload | asr
    key: str
    row: str | None = None
    upload_id: str | None = None


@dataclass
class ContentPlan:
    user_id: str
    transfer: bool = False
    keep_workspace_ids: list[str] = field(default_factory=list)
    delete_workspace_ids: list[str] = field(default_factory=list)
    delete_thread_ids: list[str] = field(default_factory=list)
    computer_ids: list[str] = field(default_factory=list)
    store_prefixes: list[str] = field(default_factory=list)
    drive_space_ids: list[str] = field(default_factory=list)
    automation_ids: list[str] = field(default_factory=list)
    candidates: list[Candidate] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ContentPlan:
        fields = dict(data)
        fields["candidates"] = [Candidate(**c) for c in data.get("candidates") or ()]
        return cls(**fields)


@dataclass
class LiveReferences:
    """Keys per bucket and large-upload ids that surviving data still names."""

    keys: dict[str, set[str]] = field(
        default_factory=lambda: {BUCKET_MAIN: set(), BUCKET_CHAT_UPLOAD: set(), BUCKET_ASR: set()}
    )
    upload_ids: set[str] = field(default_factory=set)

    def add(self, bucket: str, key: str | None) -> None:
        if key:
            self.keys.setdefault(bucket, set()).add(_ref_key(key))

    def holds(self, c: Candidate) -> bool:
        if c.upload_id and c.upload_id in self.upload_ids:
            return True
        return _ref_key(c.key) in self.keys.get(c.bucket, set())


def _keep_prefix(prefix: str, label: str, keep_workspace_ids: list[str]) -> bool:
    for ws in keep_workspace_ids:
        ns = f"{label}.workspaces.{store_label(ws)}"
        if prefix == ns or prefix.startswith(ns + "."):
            return True
    return False


async def compute_content_plan(conn: Any, user_id: str, *, transfer: bool = False) -> ContentPlan:
    """The member's private content as of now, read on ``conn`` in the caller's transaction.

    ``transfer`` is the plan the transfer's last step takes (§11.3): its
    threads have moved to the admin, so only those with personal integration
    data, which do not move, are deleted; and it lists no Drive space.
    """
    label = store_label(user_id)
    keep, delete_ws = await sql.select_member_workspaces(conn, user_id)
    threads = await sql.select_member_threads(
        conn, user_id, keep, personal_integration_only=transfer
    )
    prefixes = [
        p for p in await sql.select_store_prefixes(conn, label) if not _keep_prefix(p, label, keep)
    ]
    plan = ContentPlan(
        user_id=user_id,
        transfer=transfer,
        keep_workspace_ids=keep,
        delete_workspace_ids=delete_ws,
        delete_thread_ids=threads,
        computer_ids=await sql.select_member_computers(conn, user_id),
        store_prefixes=prefixes,
        # The transfer plan leaves the member's personal Drive space alone (neither
        # deleted nor handed over): Drive is off, and what becomes of it is decided
        # with the Drive handover once Drive is turned on.
        drive_space_ids=(
            [] if transfer else await sql.select_personal_drive_spaces(conn, user_id)
        ),
        automation_ids=await sql.select_personal_automations(conn, user_id, keep),
    )

    # One entry per object, holding every plan record that names it: rows
    # sharing a key (two transcription jobs on one source) are all deleted,
    # the object once.
    found: dict[tuple[str, str], list[Candidate]] = {}

    def add(c: Candidate) -> None:
        if not c.key:
            return
        held = found.setdefault((c.bucket, _ref_key(c.key)), [])
        if c.row is None:
            if not held:
                held.append(c)
            return
        held[:] = [h for h in held if h.row is not None]
        if all((h.role, h.row) != (c.role, c.row) for h in held):
            held.append(c)

    for rid, key in await user_chat_attachment_keys(conn, user_id):
        add(Candidate("attachment", BUCKET_MAIN, key, rid))
    for rid, key in await user_chat_upload_keys(conn, user_id):
        add(Candidate("chat_upload", BUCKET_CHAT_UPLOAD, key, rid, upload_id=rid))
    for rid, key in await user_transcription_keys(conn, user_id):
        add(Candidate("transcription", BUCKET_ASR, key, rid))
    history = await thread_attachment_refs(conn, threads)
    for ref in history:
        if ref.object_key:
            add(Candidate("attachment", BUCKET_MAIN, ref.object_key))
    history_uploads = sorted({r.upload_id for r in history if r.upload_id})
    for rid, key in await sql.select_upload_keys_by_id(conn, history_uploads):
        add(Candidate("chat_upload", BUCKET_CHAT_UPLOAD, key, rid, upload_id=rid))
    for rid, key in await thread_chart_snapshot_keys(conn, threads):
        add(Candidate("chart_snapshot", BUCKET_CHAT_UPLOAD, key, rid))
    if f"{label}.memos" in prefixes:
        for rid, key in await memo_binary_keys(conn, label):
            add(Candidate("memo", BUCKET_MAIN, key, rid))

    plan.candidates = sorted(
        (c for held in found.values() for c in held), key=lambda c: (c.role, c.key, c.row or "")
    )
    return plan


async def find_live_references(conn: Any, plan: ContentPlan) -> LiveReferences:
    """Everything outside ``plan`` that still names an object: other threads, other people's rows and memos,
    and the member's uploads and transcriptions a surviving workspace holds.

    Correct both before and after the plan's rows are deleted, since the
    plan's threads are excluded by id. Run it in one read-only transaction.
    """
    uid = plan.user_id
    refs = LiveReferences()
    for ref in await thread_attachment_refs(conn, plan.delete_thread_ids, exclude=True):
        refs.add(BUCKET_MAIN, ref.object_key)
        if ref.upload_id:
            refs.upload_ids.add(ref.upload_id)
    for _rid, key in await thread_chart_snapshot_keys(conn, plan.delete_thread_ids, exclude=True):
        refs.add(BUCKET_CHAT_UPLOAD, key)
    for _rid, key in await user_chat_attachment_keys(conn, uid, exclude=True):
        refs.add(BUCKET_MAIN, key)
    for rid, key in await user_chat_upload_keys(conn, uid, exclude=True):
        refs.add(BUCKET_CHAT_UPLOAD, key)
        refs.upload_ids.add(rid)
    for rid, key in await sql.select_held_member_uploads(
        conn, uid, plan.delete_thread_ids, plan.delete_workspace_ids
    ):
        refs.add(BUCKET_CHAT_UPLOAD, key)
        refs.upload_ids.add(rid)
    for _rid, key in await user_transcription_keys(conn, uid, exclude=True):
        refs.add(BUCKET_ASR, key)
    for key in await sql.select_bound_transcription_keys(
        conn, uid, plan.delete_thread_ids, plan.delete_workspace_ids
    ):
        refs.add(BUCKET_ASR, key)
    for _rid, key in await memo_binary_keys(conn, store_label(uid), exclude=True):
        refs.add(BUCKET_MAIN, key)
    return refs


def unreferenced_candidates(plan: ContentPlan, refs: LiveReferences) -> list[Candidate]:
    """The plan's candidates nothing outside it still holds: the ones the purge may delete."""
    return [c for c in plan.candidates if not refs.holds(c)]


Renew = Callable[[], Awaitable[None]]
Fence = Callable[[Any], Awaitable[None]]


def _owners_machine(kind: str | None) -> bool:
    """A machine its owner brought keeps its folders, as ``WorkspaceManager.delete_workspace`` decides."""
    from harness.core.sandbox.providers import provider_class

    if not kind:
        return False
    try:
        return not provider_class(kind).recreatable
    except ValueError:
        return True


async def purge_sandboxes(plan: ContentPlan, *, renew: Renew, fence: Fence) -> dict[str, str]:
    """Tombstone every workspace in ``W_del``, then remove each planned computer left empty (§11.3).

    The workspaces go through the database delete, which takes Home too and
    leaves the upload objects to the reference check. A computer still holding
    a kept workspace stays, stopped. Answers ``{computer_id: retired | gone |
    kept:<code>}``; a ``busy`` refusal raises, for the step to retry. ``renew``
    runs before each workspace and computer; ``fence`` runs first and last
    inside each write's transaction, holding the caller's claim for the commit,
    and raises once another worker has taken it over or the lease has run out.
    """
    from src.server.contracts.computer_errors import ComputerRemovalRefused, Retirement
    from src.server.database import computer as computer_db
    from src.server.database import workspace as workspace_db

    async with get_db_connection() as conn:
        bindings = await sql.select_workspace_computers(conn, plan.delete_workspace_ids)
    for workspace_id in plan.delete_workspace_ids:
        await renew()
        computer_id, kind = bindings.get(workspace_id, (None, None))
        async with get_db_connection() as conn, conn.transaction():
            await fence(conn)
            await workspace_db.delete_workspace(
                workspace_id, conn=conn, bound_to=computer_id, keep_folder=_owners_machine(kind)
            )
            # Again before commit: the lease may have run out while the delete
            # waited on the workspace's row lock.
            await fence(conn)

    results: dict[str, str] = {}
    for computer_id in plan.computer_ids:
        await renew()
        computer = await computer_db.get_computer(computer_id)
        if computer is None:
            results[computer_id] = Retirement.GONE.value
            continue
        async with get_db_connection() as conn:
            if await sql.computer_holds_workspaces(conn, computer_id, plan.keep_workspace_ids):
                results[computer_id] = f"kept:{Retirement.PUBLISHED_REPORTS.value}"
                continue
            if computer.get("is_primary"):
                # Committed before the remove, which reads the row afresh and
                # would refuse a primary as the user's only computer.
                async with conn.transaction():
                    await fence(conn)
                    await sql.clear_primary_computer(conn, computer_id, plan.user_id)
                    await fence(conn)
        from src.server.services.workspace_manager import WorkspaceManager

        try:
            await WorkspaceManager.get_instance().remove_computer_for_owner(
                computer, named=(), delete_files=False, remove_key=True
            )
            results[computer_id] = Retirement.RETIRED.value
        except ComputerRemovalRefused as exc:
            if exc.code is Retirement.BUSY:
                raise
            results[computer_id] = f"kept:{Retirement(exc.code).value}"
        except ValueError:
            results[computer_id] = Retirement.GONE.value
    return results


async def delete_plan_threads(plan: ContentPlan, *, renew: Renew) -> int:
    """Delete the plan's threads and their checkpoints the way the web delete does; a thread already gone is a no-op."""
    from src.server.services import pending_work
    from src.server.services.commands import control

    for thread_id in plan.delete_thread_ids:
        # Each delete commits on the mutation fence's own session, so the claim
        # is renewed right before every one rather than once a batch.
        await renew()
        await control.delete_thread_ending_commands(
            thread_id,
            before_delete=lambda conn, tid=thread_id: pending_work.thread_deleted(tid, conn=conn),
        )
    return len(plan.delete_thread_ids)


async def drop_skill_archives(user_id: str, keys: list[str]) -> None:
    """Drop the member's skill archive objects once their rows are deleted, the way a
    skill delete does (``drop_archive_if_unused``: only a key no row still names)."""
    from src.server.services.user_skills.materialize import drop_archive_if_unused

    for key in keys:
        await drop_archive_if_unused(user_id, key)


OBJECTS_PER_RENEW = 50

# Plan records that hold a candidate's object; deleted once their objects are.
_ROW_ROLES = frozenset({"attachment", "chat_upload", "transcription"})


def _bucket_deleter(c: Candidate) -> Callable[[str], bool] | None:
    """The existing delete for the candidate's bucket, or ``None`` when that bucket is not configured.

    The main bucket's delete is a stub answering ``False`` with storage off,
    so an unconfigured bucket holds nothing to delete.
    """
    if c.role == "chart_snapshot":
        from src.dalton import channel_snapshot_storage

        if not channel_snapshot_storage.is_snapshot_storage_configured():
            return None
        return channel_snapshot_storage.delete_snapshot_object
    if c.bucket == BUCKET_CHAT_UPLOAD:
        from src.dalton import chat_upload_storage

        if not chat_upload_storage.is_chat_upload_storage_configured():
            return None
        return chat_upload_storage.delete_object
    if c.bucket == BUCKET_ASR:
        from src.dalton import transcription_storage

        if not transcription_storage.is_transcription_storage_configured():
            return None
        return transcription_storage.delete_object
    from src.utils import storage

    if not storage.is_storage_enabled():
        return None
    return storage.delete_object


async def delete_unreferenced_objects(
    plan: ContentPlan, *, renew: Renew
) -> tuple[dict[str, list[str]], dict[str, int]]:
    """Recheck the plan's candidates and delete the objects nothing outside it holds (§11.4).

    The check reads everything surviving in one read-only snapshot. Each
    unreferenced object goes through its bucket's delete; a delete answering
    ``False`` (bucket configured) or raising raises, for the step to retry the
    whole frozen list. Answers ``(rows, stats)``: the plan records whose
    objects are all deleted and none still referenced, ``{role: [row ids]}``,
    for the caller to delete; and counts for ``summary_json``.
    """
    async with get_db_connection() as conn:
        async with conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            refs = await find_live_references(conn, plan)
    free = unreferenced_candidates(plan, refs)
    held = {(c.role, c.row) for c in plan.candidates if refs.holds(c)}
    objects = list({(c.bucket, _ref_key(c.key)): c for c in free}.values())

    for i, c in enumerate(objects):
        if i % OBJECTS_PER_RENEW == 0:
            await renew()
        delete = _bucket_deleter(c)
        if delete is None:
            continue
        if not await asyncio.to_thread(delete, c.key):
            raise RuntimeError(f"could not delete {c.role} object {c.key!r} in bucket {c.bucket}")

    rows: dict[str, list[str]] = {}
    for c in free:
        if c.role in _ROW_ROLES and c.row and (c.role, c.row) not in held:
            ids = rows.setdefault(c.role, [])
            if c.row not in ids:
                ids.append(c.row)
    # Counted per object, as deleted: rows sharing one key count once.
    planned = len({(c.bucket, _ref_key(c.key)) for c in plan.candidates})
    stats = {
        "candidates": planned,
        "deleted": len(objects),
        "kept": planned - len(objects),
    }
    return rows, stats
