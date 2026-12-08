"""The agent's turn workflow: an async SSE generator.

This module contains the ``astream_agent_workflow`` async generator.
Request preparation, persistence,
error handling, and streaming logic is delegated to ``request_prep`` and
``services.runs.admission``; the agent's own concerns (workspace session,
sandbox, background subagent orchestration, completion callback)
remain inline.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from datetime import datetime
from functools import partial
from typing import Any

from fastapi import HTTPException
from langgraph.types import Command

from harness.core.project_context import ProjectContext, run_with_project
from src.server import runtime
from src.server.database.conversation.threads_read import (
    read_thread_subagents_allowed,
)
from src.server.services.shared_workspaces.member_context import (
    for_turn as member_context_for_turn,
    replaced_turn_typed,
)
from src.server.services.shared_workspaces.turn import TurnIdentity
from src.server.services.forks.carry import ForkTurnStart
from src.server.services.forks.start import ThreadStart
from src.server.database.workspace import update_workspace_activity
from src.server.services.commands.mirror import mirror_computer
from src.server.services.computer_disk import TURN_MEASURE_MIN_INTERVAL_SECONDS
from src.server.services.drive import former_memos
from src.server.services.computer_usage.causes import computer_cause, turn_cause
from src.server.services.history.window import runs_held
from src.server.services.llm.claude_code import run_stamp
from src.server.services.runs.pending_input import (
    needs_resend,
    pending_input_stamp,
)
from src.server.services.runs.sse_producer import RunSSEProducer
from src.server.services.turn_awake import held_awake
from src.server.models.chat import (
    ChatRequest,
    serialize_hitl_response_map,
)
from src.server.services.background_registry_store import BackgroundRegistryStore
from src.server.services.runs import restart_drain
from src.server.services.runs.executor import LocalRunExecutor
from src.server.services.workspace_manager import WorkspaceManager
from src.observability import (
    chat_turn_phase_duration_ms,
    safe_record,
)
from src.server.utils.directive_context import (
    build_directive_reminder,
    parse_directive_contexts,
)
from src.server.utils.widget_context import (
    build_widget_context_reminder,
    parse_widget_contexts,
    serialize_widget_contexts_for_metadata,
)
from src.server.utils.credit_resume_context import build_credit_resume_update
from src.server.handlers.chat import pack_context
from src.server.models.chat_attachment import TurnAttachments
from src.server.services.chat_attachment_turns import (
    mark_sent as mark_attachments_sent,
    refuse_too_large,
    resolve_turn_attachments,
)
from src.server.database.conversation.queries import set_run_query_metadata
from src.server.database.conversation.senders import UNTYPED_KEY
from src.server.utils.multimodal_context import (
    build_attachment_metadata,
    drop_gone_metadata,
)

from src.server.services.agent_build import build_agent_graph_with_session
from src.server.services.home_placement import HomeTurnStart
from harness.agent.middleware.compaction.brief import BRIEF_CONFIG_KEY
from harness.agent.middleware.credit_gate import run_with_credit_gate
from harness.agent.transcript.sender import escape_unrecorded

from .request_prep import (
    DISPATCH_STARTED_MARKER,
    _resolve_fork,
    build_graph_config,
    build_turn_context,
    turn_start_checkpoint_id,
    read_disk_notice,
    PriorThread,
    ensure_thread,
    keep_named_model,
    make_thread,
    init_tracking,
    inject_inline_reminders,
    logger,
    normalize_request_messages,
    prepare_skill_contexts,
    process_hitl_response,
    provenance_metadata,
    retried_on_its_surface,
    serialize_context_metadata,
    surface_stamp,
    turn_skill_names,
    turn_surface,
    user_skill_commands,
)
from src.server.contracts.turn_kinds import UNWATCHED_RUN_META, announced
from src.server.services import automation_delivery, automation_settlement
from src.server.services.credit_gate_port import build_run_credit_gate
from src.server.services.metered_charges import charge_owed
from src.server.services.report_back.handoff import carry
from src.server.contracts.handoff_keys import ORIGIN_THREAD_META
from src.server.services.runs.admission import (
    RunScope,
    begin_run,
    dedup_retransmit_or_raise,
)
from src.server.services.artifacts.comments import CommentSendScope, stamp_send
from src.server.services.turn_runtime import TurnRoute

from .admission_gate import agent_steer_of, steer_allowed, wait_or_steer
from .attachments import attach_request_files
from .error_handling import handle_workflow_error
from .agent_change import cancel_tool_calls_it_lacks, opens_afresh, set_aside_card
from src.llms.claude_code import is_claude_code_model
from src.server.services.llm.clients import is_own_key_turn
<<<<<<< HEAD:src/server/handlers/chat/ptc_run.py
from src.server.services.llm.config import apply_fetch_override  # DALTON-HOOK(automation-subscription-fallback): resolve_llm_config moved to resolve_ptc_turn_llm_config
=======
from src.server.services.llm.config import apply_fetch_override, resolve_llm_config
from src.server.services.llm.subagents import run_effort
>>>>>>> upstream/main:src/server/handlers/chat/agent_run.py
from src.server.services.llm.thread_model import NamedModel
from .steering import open_with_steers_ahead
from .run_stream_reader import stream_from_log
from .computer_acquire import (
    StoppedAwaitingComputer,
    acquire_session,
    close_stopped_while_acquiring,
)
from .detached import fire_and_forget as _fire_and_forget
from src.server.handlers.handoff_brief import brief_for_turn, brief_kept_at_head, brief_owed_at


def _turn_held(data: dict) -> str:
    """A ``turn_held`` frame. Id 0 like ``workspace_status``: it comes before
    the run has a stream to resume, so no cursor counts it."""
    return f"id: 0\nevent: turn_held\ndata: {json.dumps(data)}\n\n"


async def _admit_attachments(
    attachments: TurnAttachments,
    conn: Any,
    *,
    run_id: str,
    history: tuple[list, list] | None,
) -> None:
    """Stamp the turn's files sent in its START transaction, and correct the
    query row written there when one was no longer there to stamp, so the
    history shows what the agent is told."""
    if await mark_attachments_sent(attachments, conn) and history:
        entries, listed = history
        await set_run_query_metadata(
            conn,
            run_id,
            "attachments",
            drop_gone_metadata(entries, listed, attachments),
        )


async def _resolve_origin_meta(request, thread_id: str) -> dict:
    """The watching Chief of Staff thread (+ dispatch generation) for this run's hooks.

    The dispatch POST carries them; follow-up turns (HITL resume, user
    continuation) inherit them from the previous attempt — the origin is a
    THREAD property, so the stamp must stay sticky or later completions
    would fall out of the Chief of Staff thread's serialization chain (and their
    gen-fenced teardowns out of their dispatch incarnation).
    """
    supplied = getattr(request, "origin_home_thread_id", None)
    if supplied:
        return {
            ORIGIN_THREAD_META: supplied,
            "origin_dispatch_gen": getattr(request, "origin_dispatch_gen", None),
        }
    from src.server.database.runs import lifecycle as tl_db

    # A read failure must PROPAGATE (failing the turn start): stamping None
    # on a transient error wouldn't just mis-key this run — inheritance is
    # sticky, so every later turn would inherit the None and the thread
    # would fall out of its report-back chain permanently.
    prev = await tl_db.get_latest_attempt(thread_id)
    meta = (prev.get("metadata") or {}) if prev is not None else {}
    if not meta.get(ORIGIN_THREAD_META):
        # Only a thread a dispatch started has an origin. A generation without
        # one is a report-back's, stamped by the summary turn that answered it
        # (in Home, or by the retired Flash agent before it), and is that
        # pair's, not the thread's.
        meta = {}
    return {
        ORIGIN_THREAD_META: meta.get(ORIGIN_THREAD_META),
        "origin_dispatch_gen": meta.get("origin_dispatch_gen"),
    }


def _artifact_hook(session, *, thread_id: str, project: ProjectContext | None):
    """The finalize's pre-terminal hook: upload the sandbox images the turn's
    saved messages still name, returning each one's URL for its row."""

    async def capture_artifacts(image_paths) -> dict[str, str]:
        if not (session and session.sandbox):
            return {}
        from src.server.services.persistence.image_capture import capture_images

        return await capture_images(
            image_paths, session.sandbox, thread_id, project=project
        )

    return capture_artifacts


async def astream_agent_workflow(
    request: ChatRequest,
    thread_id: str,
    run_id: str,
    user_input: str,
    user_id: str,
    route: TurnRoute,
    identity: TurnIdentity,
    is_byok: bool = False,
    config=None,
    dispatched: bool = False,
    from_server: bool = False,
    service_token_verified: bool = False,  # DALTON-HOOK(quota-exhaustion)
    steerable: bool = True,
    run_metadata: dict | None = None,
    extra_configurable: dict | None = None,
    named_model: NamedModel | None = None,
    setup_over: asyncio.Event | None = None,
    # DALTON-HOOK(chat-large-upload): adopt provisional claim acquired pre-stream in messaging.py
    upload_preclaimed: bool = False,
):
    """Async generator that streams the agent's workflow events.

    ``run_id`` is generated at the handler entry in ``threads.py`` and is
    1:1 with ``conversation_response_id``. State (BTM, persistence, Redis
    stream key) is keyed by ``(thread_id, run_id)`` so concurrent turns
    on the same thread share no cross-turn state by construction.

    ``dispatched`` marks the call as an X-Dispatch=background invocation
    whose BTM placeholder was created upstream in ``threads.py``. It, a retry
    and ``steerable=False`` all make a running turn a 409 instead of a
    steer; see ``steer_allowed``. ``run_metadata`` is the caller's own START
    stamp on the run row, which the run's finalize hooks read.
    ``extra_configurable`` joins the graph config's ``configurable``, where
    the turn's tools read it.
    ``from_server`` says the server sent the request (its service token, or an
    automation firing in process), so the trace believes the origin it names.

    ``named_model`` is the model a client named for this thread, kept on it
    once the turn is admitted; automations never pass one. ``route`` comes
    from ``turn_route`` and has no default, so routing decides the workspace
    and the role in one place and no caller runs Home as an analyst by
    leaving one out. ``identity`` is the one the caller's own gates read,
    built here when it passes none.

    ``setup_over`` is set once the run's stream is yielding, which keeps the
    connection alive from there (``SetupKeepaliveResponse``).
    """
    workspace_id = route.workspace_id
    # The workspace whose computer and folder the turn runs in: Home's
    # stand-in while the machine Home lives on can't be reached, else the
    # thread's own. The thread, its admission and its records stay Home's.
    runs_in = route.runs_in
    # DALTON-HOOK(colleague-dispatch): resolve workspace owner B and tail-turn / origin-channel metadata
    workspace_owner_id = str(
        (extra_configurable or {}).get("workspace_owner_id")
        or (run_metadata or {}).get("workspace_owner_id")
        or user_id
    )
    is_colleague_turn = (not identity.shared) and (workspace_owner_id != str(user_id))
    # DALTON-HOOK(watchlist): strip personal watchlist context when turn does not use caller's own data
    from src.dalton.watchlist.privacy import sanitize_turn_watchlist_context

    sanitize_turn_watchlist_context(
        request,
        own_data=not identity.shared,
        user_id=user_id,
        workspace_owner_id=workspace_owner_id,
    )
    tail_turn_no_new_work = bool((run_metadata or {}).get("tail_turn_no_new_work"))
    origin_channel = str((run_metadata or {}).get("origin_channel") or "web")
    start_time = time.time()
    handler = None
    run_handle = None
    token_callback = None
    tool_tracker = None
    agent_graph = None
    turn_context = None

    # Phase timing — collects wall-clock durations for each hot-path phase.
    # Emits a single structured summary line when the workflow starts.
    _phase_times: dict[str, float] = {}
    _phase_t0 = start_time

    def _mark_phase(name: str) -> None:
        nonlocal _phase_t0
        now = time.time()
        _phase_times[name] = (now - _phase_t0) * 1000  # ms
        _phase_t0 = now

    # Owns the burst lease, admission lock, and open START row until the
    # executor's done-callback is armed (transfer_to_executor below).
    scope = RunScope(user_id=user_id, burst_slot_id=request.burst_slot_id)
    comments: CommentSendScope | None = None
    try:
        if not runtime.agent_config:
            raise HTTPException(
                status_code=503,
                detail="Agent not initialized. Check server startup logs.",
            )
        identity.refuse_other_roles(request)

        # =====================================================================
        # Admission gate
        # =====================================================================
        # Per-thread asyncio.Lock that serializes the
        # ``wait_or_steer → start_run → start_run`` window.
        # Without this, two simultaneous cold POSTs on an idle thread both
        # see "no in-flight task" in ``wait_or_steer`` and both attempt
        # START; the loser now fails on the in_progress slot index instead
        # of admitting, but serializing here routes it to steering.
        manager = LocalRunExecutor.get_instance()
        admission_lock = await manager.get_admission_lock(thread_id)
        await admission_lock.acquire()
        scope.hold_admission(admission_lock)

        # DALTON-HOOK(chat-large-upload): hold provisional attachment claims across admission and release on rejection
        from src.dalton.services.chat_uploads import ChatUploadSendScope

        async with ChatUploadSendScope(
            additional_context=(
                None if request.hitl_response else request.additional_context
            ),
            user_id=user_id,
            workspace_id=workspace_id,
            request_key=request.request_key,
            run_id=run_id,
            is_existing_colleague_thread=is_colleague_turn,
            preclaimed=upload_preclaimed,
        ) as upload_claims:
            # Idempotency probe under the admission lock: a retransmitted
            # request_key resolves to its existing run HERE, before the steering
            # or fork paths below can act on the duplicate (raises
            # DuplicateRequestError → structured duplicate_request SSE).
            await dedup_retransmit_or_raise(
                thread_id, request.request_key, except_job_id=request.steer_job_id
            )

            # DALTON-HOOK(artifact-publishing-off): defense in depth for the send
            # route's own pre-stream check (messaging.py): a request carrying file
            # comments while artifact publishing is deployment-disabled is refused
            # here too, before CommentSendScope can take (and later un-take) them.
            if request.artifact_comment_ids:
                from src.dalton.settings import is_artifact_publishing_enabled

                if not is_artifact_publishing_enabled():
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "artifact_publishing_disabled",
                            "message": "File comments are disabled on this deployment.",
                        },
                    )

            # File comments go out as this send's message, taken under its key
            # here because admission needs the message; the scope gives them back
            # if the send fails before a run or a steer takes it.
            async with CommentSendScope(
                thread_id=thread_id,
                user_id=user_id,
                owner_id=route.owner_id,
                chief_of_staff=route.role == "chief_of_staff",
                timezone=request.timezone,
            ) as comments:
                request, user_input = await comments.take(
                    request,
                    user_input,
                    make_thread=partial(
                        make_thread,
                        request,
                        thread_id,
                        workspace_id,
                        user_id,
                        # DALTON-HOOK(colleague-dispatch): a thread comments.take
                        # creates in a colleague's workspace carries the same
                        # dispatched_by metadata ensure_thread would stamp.
                        workspace_owner_id=workspace_owner_id,
                        origin_channel=origin_channel,
                        is_colleague_turn=is_colleague_turn,
                    ),
                )

                # =====================================================================
                # Early steering routing
                # =====================================================================
                # If a workflow is already running for this thread, route this POST
                # into it as a steer *before* any turn row is written. Detecting steering
                # here keeps ``conversation_queries`` clean — a steering message is
                # neither a run nor a turn (v4 identity model); its content is archived
                # on the owning response's metadata at finalize.
                workspace_manager = WorkspaceManager.get_instance()
                needs_startup = not workspace_manager.has_ready_session(runs_in)
                # When the workspace a running LocalRunExecution for this thread
                # works in was evicted/restarted, it holds a stale sandbox reference;
                # cancel it first so admission/steering routes against live state
                # only (this run isn't registered anywhere yet; its row commits at
                # START, below). Judged where that run works, not where this turn
                # would: a Home turn in the stand-in lives on when Home comes back.
                await manager.cancel_stale_workflow(
                    thread_id,
                    is_stale=lambda ws: not workspace_manager.has_ready_session(ws),
                )
                from src.server.services.thread_mutation import ThreadMutationRunner

<<<<<<< HEAD:src/server/handlers/chat/ptc_run.py
                # A send held behind a thread mutation (a /compact, the hand-off at a
                # model switch) is told why it waits, as a cold start is. Not a
                # dispatch's primer or a steer probe, which read the first frame as
                # their answer.
                held_by = (
                    None
                    if dispatched or request.steer_only
                    else await ThreadMutationRunner.get_instance().holding_verb(thread_id)
                )
                # Who wrote this send, fixed now: the turn it opens and the steer
                # it may become both name them by it.
                written_by = await identity.message_sender(request)
                # Admit a fresh turn, steer the running one, or 409 — see
                # ``wait_or_steer``; who may steer at all is ``steer_allowed``.
                # DALTON-HOOK(chat-large-upload): carry full ordered attachments and claim key on steers
                admit = partial(
                    wait_or_steer,
                    manager,
                    thread_id,
                    user_input,
=======
            # Resolve LLM config (pre-resolved by the route handler, fallback for
            # standalone use). Ahead of the metadata below on purpose: that block
            # records the model and the detected slash command, and both are read
            # off this config. Resolved late, the standalone path would stamp a
            # skill the turn then refuses, because activation gates on the
            # resolved registry while the metadata had nothing to gate on. The
            # route already resolves before this generator runs, so this only
            # moves the standalone path onto the ordering production has.
            if config is None:
                config = await resolve_llm_config(
                    runtime.agent_config,
>>>>>>> upstream/main:src/server/handlers/chat/agent_run.py
                    user_id,
                    steer_only=request.steer_only,
                    platform=request.platform,
                    device=request.device,
                    request_key=request.request_key,
                    workspace_id=workspace_id,
                    steer_job_id=request.steer_job_id,
                    # A hand-off into a running turn answers the dispatch primer
                    # with ``HandOffSteered``: that run's id and the steer's.
                    agent=agent_steer_of(request, dispatched=dispatched, run_id=run_id),
                    can_steer=steer_allowed(
                        request, dispatched=dispatched, steerable=steerable
                    ),
                    artifact_comments=request.artifact_comments,
                    shared=identity.shared,
                    written_by=written_by,
                    checked_computer_id=request.checked_computer_id,
                    additional_context=(
                        None if request.hitl_response else request.additional_context
                    ),
                    is_existing_colleague_thread=is_colleague_turn,
                    upload_claim_key=upload_claims.claim_key,
                    on_model=(request.llm_model or None) if dispatched else None,
                )
                if held_by is None:
                    ready, steering_event = await admit()
                else:
                    yield _turn_held({"status": "held", "reason": held_by})
                    ready, steering_event = await admit()
                    yield _turn_held({"status": "released"})
                if not ready:
                    # Steered: the running turn, or the turn it becomes, has it.
                    # A hand-off naming a model steers only a turn running on
                    # it, so the thread keeps that model as a turn it started
                    # would.
                    if dispatched and steering_event:
                        await keep_named_model(thread_id, named_model)
                    upload_claims.mark_admitted()
                    await comments.admitted()
                    await scope.release_slot()
                    # Release admission immediately — no workflow will register
                    # under this lock, so holding it would needlessly block any
                    # follow-up POST.
                    scope.release_admission()
                    if steering_event:
                        yield steering_event
                    return

                # =====================================================================
                # Database Persistence Setup
                # =====================================================================

                if comments.made_thread:
                    prior_thread = PriorThread()
                else:
                    # DALTON-HOOK(colleague-dispatch): pass workspace_owner_id and origin_channel to ensure_thread for colleague thread metadata
                    prior_thread = await ensure_thread(
                        request,
                        thread_id,
                        workspace_id,
                        user_id,
                        initial_query=user_input,
                        row_ensured=comments.row_ensured,
                        **(
                            {
                                "workspace_owner_id": workspace_owner_id,
                                "origin_channel": origin_channel,
                                "is_colleague_turn": True,
                            }
                            if is_colleague_turn
                            else {}
                        ),
                    )
                await identity.begin(thread_id)
                # /retry builds its attempt with no surface: it runs where the
                # attempt it retries did, under the same rules.
                request, inherits_rules = await retried_on_its_surface(request)
                # The attempts this turn may continue, read once for all it carries.
                prior = await carry.prior_attempt(request, thread_id)
                # DALTON-HOOK(agent-switch-model): preserve retried run's persisted origin for tool-level gating
                retried_origin: str | None = None
                if request.retry_of_run_id and prior.retried is not None:
                    from src.server.services.llm.thread_model import (
                        resolve_retried_turn_origin,
                    )

                    retried_origin = await resolve_retried_turn_origin(
                        thread_id, prior.retried
                    )
                disk_free_mb, disk_known = await read_disk_notice(runs_in)
                # Read once: the prompt states only what ``stated`` keeps, and a
                # shared turn's member context reads the rest.
                own_profile = await identity.own_profile()
                user_profile = identity.stated(own_profile)
                # DALTON-HOOK(i18n): a user with no saved users.locale gets the Dalton default (zh-CN), matching the web UI
                from src.dalton.user_locale import with_default_locale

                user_profile = with_default_locale(user_profile)
                home = await HomeTurnStart.read(
                    user_id, route, retry=bool(request.retry_of_run_id)
                )
                fork_start = ForkTurnStart.read(prior_thread.fork, request, prior_thread.title)
                turn_context = build_turn_context(
                    request,
                    prior_thread,
                    user_profile=user_profile,
                    disk_free_mb=disk_free_mb,
                    disk_known=disk_known,
                    inherits_rules=inherits_rules,
                    sent_at=start_time,
                    carried_unwatched=carry.carried_unwatched(request, prior),
                    home_away=home.away,
                    home_back=home.back,
                )

                query_type, fork = _resolve_fork(request=request, thread_id=thread_id)
                is_checkpoint_replay = bool(request.checkpoint_id and not request.messages)

                # Resolve LLM config (pre-resolved by the route handler, fallback for
                # standalone use). Ahead of the metadata below on purpose: that block
                # records the model and the detected slash command, and both are read
                # off this config. Resolved late, the standalone path would stamp a
                # skill the turn then refuses, because activation gates on the
                # resolved registry while the metadata had nothing to gate on. The
                # route already resolves before this generator runs, so this only
                # moves the standalone path onto the ordering production has.
                if config is None:
                    # DALTON-HOOK(automation-subscription-fallback): resolve LLM config with automation subscription fallback
                    # DALTON-HOOK(team-model-catalog): bind resume_verify_scope on standalone/automation refire so verify_resume_route runs before client build
                    from contextlib import nullcontext

                    from src.dalton.services.automation_subscription_fallback import (
                        resolve_ptc_turn_llm_config,
                    )
                    from src.dalton.services.team_model_catalog.snapshot import (
                        resume_verify_scope,
                    )

                    _resume_src_id = getattr(request, "resume_of_run_id", None)
                    with (
                        resume_verify_scope(str(_resume_src_id), thread_id=thread_id)
                        if _resume_src_id
                        else nullcontext()
                    ):
                        config, run_metadata = await resolve_ptc_turn_llm_config(
                            setup.agent_config, user_id, request, is_byok=is_byok, thread_id=thread_id,
                            workspace_id=workspace_id, identity=identity, role=route.role, run_metadata=run_metadata,
                            service_token_verified=service_token_verified,  # DALTON-HOOK(quota-exhaustion)
                            run_id=run_id,  # DALTON-HOOK(budget-gate)
                            defer_cash_reservation=True,  # DALTON-HOOK(budget-gate)
                        )

                # Persist query start
                feedback_action = None
                query_content = user_input
                effective_model = config.llm.name if config and config.llm else None
                # Off the resolved credential, not off ``is_byok``: that flag answers
                # which ladder to try, and an automation with only an OAuth token
                # passes it false while still paying its own vendor bill.
                own_key = is_own_key_turn(config)
                query_metadata = {
                    # The resolved one: a request may name a former Home row.
                    "workspace_id": workspace_id,
                    **home.query_metadata(),
                }
                if effective_model:
                    query_metadata["llm_model"] = effective_model
                query_metadata.update(provenance_metadata(request))

                # Extract attachment and context metadata for display in history
                # (skipped for HITL resumes)
                turn_attachments = TurnAttachments()
                # The history's entries and the files they were built from.
                attachment_history: tuple[list, list] | None = None
                widget_ctxs = parse_widget_contexts(request.additional_context)
                chart_selections = parse_chart_selection_contexts(
                    request.additional_context
                )
                if request.additional_context and not request.hitl_response:
                    # Resolved once, for this user, before anything reads them; a
                    # retry resolves the same uploaded ids again.
                    turn_attachments = await resolve_turn_attachments(
                        request.additional_context, user_id
                    )
                    await refuse_too_large(turn_attachments, user_id, runs_in)
                    # DALTON-HOOK(chat-large-upload): record ordered history attachment metadata for inline + chat_upload items
                    from src.dalton.services.chat_uploads import (
                        build_ordered_turn_attachment_metadata,
                        extract_chat_upload_contexts,
                    )

                    chat_upload_ctxs = extract_chat_upload_contexts(
                        request.additional_context
                    )
                    # A retry writes no query row, so a second upload would be
                    # stored for nothing.
                    if (turn_attachments or chat_upload_ctxs) and not request.retry_of_run_id:
                        inline_meta = (
                            await build_attachment_metadata(turn_attachments, thread_id)
                            if turn_attachments
                            else []
                        )
                        if inline_meta and not chat_upload_ctxs:
                            attachment_history = (
                                inline_meta,
                                list(turn_attachments.files),
                            )
                        att_meta = await build_ordered_turn_attachment_metadata(
                            request.additional_context,
                            inline_metadata=inline_meta,
                            user_id=user_id,
                            workspace_id=workspace_id,
                        )
                        if att_meta:
                            query_metadata["attachments"] = att_meta
                    if widget_ctxs:
                        query_metadata["widget_contexts"] = (
                            serialize_widget_contexts_for_metadata(widget_ctxs)
                        )
                    if chart_selections:
                        query_metadata["chart_selections"] = (
                            serialize_chart_selections_for_metadata(chart_selections)
                        )

                # Persist lightweight additional_context + slash command fallback
                # (serialize_context_metadata's slash-command branch already guards
                # on `not request.hitl_response`, so this is safe to call always.)
                if not request.hitl_response:
                    # DALTON-HOOK(skills-registry): pass per-user skill commands and allowed skills into slash-command detection
                    serialize_context_metadata(
                        request,
                        query_metadata,
                        user_input,
                        extra_commands=user_skill_commands(config),
                        allowed_skills=turn_skill_names(config),
                    )

                if request.artifact_comments:
                    query_metadata["artifact_comments"] = (
                        request.artifact_comments.model_dump(mode="json")
                    )

                if request.hitl_response:
                    prepared = process_hitl_response(request)
                    feedback_action = prepared.feedback_action
                    query_content = prepared.query_content
                    query_metadata.update(prepared.metadata)

                # =====================================================================
                # START txn (v4): query row + in_progress run row + thread projection
                # in one transaction (begin_run owns the attempt-chain derivation).
                # =====================================================================
                # Resolved ONCE and reused by the tracker re-mark below: the raw
                # request field is empty on public follow-ups (HITL resume, user
                # continuation), and stamping the durable row with the inherited gen
                # while re-marking the tracker with None would make a live admitted
                # run read as unadmitted to the fenced-teardown probe.
                # A firing's turn is not started on a process that is draining:
                # its executor hands the firing to the next process instead.
                if (run_metadata or {}).get("automation_execution_id") and restart_drain.draining():
                    raise restart_drain.Draining()
                origin_meta = await _resolve_origin_meta(request, thread_id)
                carried = carry.carried_pair(request, prior)
                firing = carry.carried_firing(request, prior)
                # A resume or a retry names no automation run of its own: it sends for
                # the one the turn it continues sent for.
                if automation_delivery.delivery_of_turn(extra_configurable or {}) is None:
                    sends_for = carry.carried_delivery(request, prior)
                    if sends_for:
                        extra_configurable = {**(extra_configurable or {}), **sends_for}
                # DALTON-HOOK(dispatch-delivery): restore automation execution identity on resumed firing turns
                if firing:
                    updated_configurable = dict(extra_configurable or {})
                    if firing.get("automation_execution_id") and not updated_configurable.get(
                        "automation_execution_id"
                    ):
                        updated_configurable["automation_execution_id"] = str(
                            firing["automation_execution_id"]
                        )
                    if firing.get("automation_id") and not updated_configurable.get(
                        "turn_origin_automation_id"
                    ):
                        updated_configurable["turn_origin_automation_id"] = str(
                            firing["automation_id"]
                        )
                    extra_configurable = updated_configurable

                # DALTON-HOOK(automation-subscription-fallback): mark execution row on START when a turn fell back
                _fb_exec_id = None
                if isinstance(run_metadata, dict) and isinstance(
                    run_metadata.get("subscription_fallback"), dict
                ):
                    _fb_exec_id = (
                        run_metadata.get("automation_execution_id")
                        or (firing or {}).get("automation_execution_id")
                        or run_metadata["subscription_fallback"].get("execution_id")
                    )

                # DALTON-HOOK(colleague-access): cross-user analyst turns immediately pause workspace auto-publish inside the START transaction
                from src.dalton.settings import is_dalton_sharing_auth_enabled

                _is_cross_user_analyst = bool(
                    is_dalton_sharing_auth_enabled()
                    and route.role == "analyst"
                    and workspace_owner_id
                    and str(workspace_owner_id) != str(user_id)
                )

                # DALTON-HOOK(budget-gate): bind unattended cash fallback reservation into START txn so duplicate/failed START never leaks reservations
                _pending_ucash = getattr(config, "_dalton_unattended_cash_fallback", None)
                _has_pending_ucash = bool(
                    isinstance(_pending_ucash, dict) and _pending_ucash.get("pending") is True
                )

                # DALTON-HOOK(automation-continuation-identity): take over firing inside START txn after FOR UPDATE lock on execution
                async def _on_start(conn) -> None:
                    if turn_attachments:
                        await _admit_attachments(
                            turn_attachments,
                            conn,
                            run_id=run_id,
                            history=attachment_history,
                        )
                    if firing:
                        await automation_settlement.take_over_firing(
                            firing["automation_execution_id"], run_id, conn=conn
                        )
                    if _fb_exec_id:
                        from src.dalton.services.automation_subscription_fallback import (
                            mark_execution_subscription_fallback,
                        )

                        await mark_execution_subscription_fallback(
                            str(_fb_exec_id), conn=conn
                        )
                    if _has_pending_ucash:
                        # DALTON-HOOK(budget-gate): reserve cash budget for pre-selected model inside START txn
                        from fastapi import HTTPException as _HTTPException

                        from src.dalton.llm.unattended_cash_fallback import (
                            build_cash_budget_exhausted_http_exception,
                            reserve_unattended_cash_fallback,
                        )

                        admission = await reserve_unattended_cash_fallback(
                            subject_id=str(_pending_ucash.get("subject_id") or identity.recorded_as),
                            user_id=str(_pending_ucash.get("user_id") or user_id),
                            run_id=run_id,
                            model_pref=_pending_ucash.get("model_pref"),
                            selected_model=_pending_ucash.get("model_name"),
                            allow_byok=bool(_pending_ucash.get("allow_byok", True)),
                            conn=conn,
                        )
                        if admission.status == "budget_exhausted" and admission.verdict is not None:
                            raise build_cash_budget_exhausted_http_exception(admission.verdict)
                        if not admission.admitted or admission.verdict is None:
                            raise _HTTPException(
                                status_code=503,
                                detail={
                                    "type": "dalton_budget_unavailable",
                                    "message": admission.message
                                    or "无人值守现金保底额度预留失败，请稍后重试。",
                                },
                            )
                        _pending_ucash["verdict"] = admission.verdict
                        _pending_ucash["pending"] = False
                        if admission.model_name:
                            _pending_ucash["model_name"] = admission.model_name
                    # DALTON-HOOK(colleague-access): atomically stamp pending_outbound_confirm on workspace before START commits
                    if _is_cross_user_analyst and workspace_id:
                        from src.dalton.colleague_outbound_guard import (
                            mark_workspace_pending_outbound_confirm,
                        )

                        marked = await mark_workspace_pending_outbound_confirm(
                            workspace_id, run_id=run_id, conn=conn
                        )
                        if not marked:
                            raise RuntimeError(
                                f"Failed to persist pending_outbound_confirm for workspace {workspace_id}"
                            )

                # Before START, which writes an edited or regenerated turn's query
                # row anew, without the origin that tells whether a person typed it.
                replaced_typed = await replaced_turn_typed(identity, request, thread_id)
                if replaced_typed is False:
                    # A retry of this attempt reads the row START writes, not the
                    # turn it replaced.
                    query_metadata[UNTYPED_KEY] = True

                # DALTON-HOOK(dalton-tools): preserve mount-only marker across consecutive HITL resumes of an automation run
                from src.dalton.tools import is_automation_tool_mount_turn

                _hitl_resumes_automation = is_automation_tool_mount_turn(
                    hitl_resume=bool(request.hitl_response),
                    latest_attempt=prior.latest,
                )

                run_handle = await begin_run(
                    request,
                    scope=scope,
                    thread_id=thread_id,
                    run_id=run_id,
                    workspace_id=workspace_id,
                    identity=identity,
<<<<<<< HEAD:src/server/handlers/chat/ptc_run.py
                    is_byok=is_byok,
                    query_content=query_content,
                    query_type=query_type,
                    feedback_action=feedback_action,
                    query_metadata=query_metadata,
                    fork=fork,
                    is_checkpoint_replay=is_checkpoint_replay,
                    extra_run_metadata={
                        **origin_meta,
                        **carried,
                        **surface_stamp(
                            request,
                            prior_thread,
                            inherits_rules=turn_context.inherits_rules,
                        ),
                        **automation_delivery.turn_metadata(extra_configurable),
                        # Recorded once, here, either way: a restart's resume
                        # reads it off the run, to keep one of a watched turn
                        # watched, and a run without it predates the stamp.
                        UNWATCHED_RUN_META: turn_context.unwatched,
                        **run_stamp(config),
                        # Per attempt, since a retry or an automation's turn may
                        # run another model than the turn's query row recorded.
                        **({"llm_model": effective_model} if effective_model else {}),
                        # DALTON-HOOK(team-model-catalog): mark personal custom-model runs so START
                        # snapshots never confuse a personal model with a same-name team catalog model.
                        **(
                            {"model_source": "custom"}
                            if isinstance(
                                getattr(getattr(config, "llm_client", None), "metadata", None), dict
                            )
                            and config.llm_client.metadata.get("is_custom_model")
                            else {}
                        ),
                        # DALTON-HOOK(team-model-catalog): include configured fallback_models so turn START snapshot covers fallbacks
                        **(
                            {"fallback_models": list(config.llm.fallback)}
                            if config and getattr(config, "llm", None) and getattr(config.llm, "fallback", None)
                            else {}
                        ),
                        **firing,
                        **home.run_metadata(),
                        **identity.stamp(run_metadata),
                        # DALTON-HOOK(agent-switch-model): persist retried_origin on retry run row so retry-of-retry preserves it
                        **({"retried_origin": retried_origin} if retried_origin else {}),
                        # DALTON-HOOK(dalton-tools): persist mount-only marker so consecutive HITL resumes keep automation tools
                        **(
                            {"automation_tool_mount": True}
                            if _hitl_resumes_automation
                            else {}
                        ),
                        # DALTON-HOOK(colleague-access): persist agent_role and initial cross-user analyst outbound guard flag
                        "agent_role": route.role,
                        **(
                            {"colleague_outbound_blocked": True}
                            if _is_cross_user_analyst
                            else {}
                        ),
                    },
                    in_start=home.in_start(
                        user_id,
                        run_id,
                        _on_start
                        if (
                            turn_attachments
                            or firing
                            or _fb_exec_id
                            or _has_pending_ucash
                            or _is_cross_user_analyst
                        )
                        else None,
=======
                    role=route.role,
                )

            # Persist query start
            feedback_action = None
            query_content = user_input
            effective_model = config.llm.name if config and config.llm else None
            # Off the resolved credential, not off ``is_byok``: that flag answers
            # which ladder to try, and an automation with only an OAuth token
            # passes it false while still paying its own vendor bill.
            own_key = is_own_key_turn(config)
            query_metadata = {
                # The resolved one: a request may name a former Home row.
                "workspace_id": workspace_id,
                **home.query_metadata(),
            }
            if effective_model:
                query_metadata["llm_model"] = effective_model
            query_metadata.update(provenance_metadata(request))

            # Extract attachment and context metadata for display in history
            # (skipped for HITL resumes)
            turn_attachments = TurnAttachments()
            # The history's entries and the files they were built from.
            attachment_history: tuple[list, list] | None = None
            widget_ctxs = parse_widget_contexts(request.additional_context)
            pack_added = pack_context.read(request)
            if request.additional_context and not request.hitl_response:
                # Resolved once, for this user, before anything reads them; a
                # retry resolves the same uploaded ids again.
                turn_attachments = await resolve_turn_attachments(
                    request.additional_context, user_id
                )
                await refuse_too_large(turn_attachments, user_id, runs_in)
                # A retry writes no query row, so a second upload would be
                # stored for nothing.
                if turn_attachments and not request.retry_of_run_id:
                    query_metadata["attachments"] = await build_attachment_metadata(
                        turn_attachments, thread_id
                    )
                    attachment_history = (
                        query_metadata["attachments"],
                        list(turn_attachments.files),
                    )
                if widget_ctxs:
                    query_metadata["widget_contexts"] = (
                        serialize_widget_contexts_for_metadata(widget_ctxs)
                    )
                # The server's own keys win: a reader of the row takes each
                # one as the server wrote it.
                for key, value in pack_added.metadata.items():
                    if key in query_metadata:
                        logger.warning(
                            "Dropped a pack's chat context value for %r: the "
                            "query row already holds that key",
                            key,
                        )
                    else:
                        query_metadata[key] = value

            # Persist lightweight additional_context + slash command fallback
            # (serialize_context_metadata's slash-command branch already guards
            # on `not request.hitl_response`, so this is safe to call always.)
            if not request.hitl_response:
                serialize_context_metadata(
                    request,
                    query_metadata,
                    user_input,
                    extra_commands=user_skill_commands(config),
                    allowed_skills=turn_skill_names(config),
                )

            if request.artifact_comments:
                query_metadata["artifact_comments"] = (
                    request.artifact_comments.model_dump(mode="json")
                )

            if request.hitl_response:
                prepared = process_hitl_response(request)
                feedback_action = prepared.feedback_action
                query_content = prepared.query_content
                query_metadata.update(prepared.metadata)

            # =====================================================================
            # START txn (v4): query row + in_progress run row + thread projection
            # in one transaction (begin_run owns the attempt-chain derivation).
            # =====================================================================
            # Resolved ONCE and reused by the tracker re-mark below: the raw
            # request field is empty on public follow-ups (HITL resume, user
            # continuation), and stamping the durable row with the inherited gen
            # while re-marking the tracker with None would make a live admitted
            # run read as unadmitted to the fenced-teardown probe.
            # A firing's turn is not started on a process that is draining:
            # its executor hands the firing to the next process instead.
            if (run_metadata or {}).get("automation_execution_id") and restart_drain.draining():
                raise restart_drain.Draining()
            origin_meta = await _resolve_origin_meta(request, thread_id)
            carried = carry.carried_pair(request, prior)
            firing = carry.carried_firing(request, prior)
            # A resume or a retry names no automation run of its own: it sends for
            # the one the turn it continues sent for.
            if automation_delivery.delivery_of_turn(extra_configurable or {}) is None:
                sends_for = carry.carried_delivery(request, prior)
                if sends_for:
                    extra_configurable = {**(extra_configurable or {}), **sends_for}
            # Before START, which writes an edited or regenerated turn's query
            # row anew, without the origin that tells whether a person typed it.
            replaced_typed = await replaced_turn_typed(identity, request, thread_id)
            if replaced_typed is False:
                # A retry of this attempt reads the row START writes, not the
                # turn it replaced.
                query_metadata[UNTYPED_KEY] = True
            run_handle = await begin_run(
                request,
                scope=scope,
                thread_id=thread_id,
                run_id=run_id,
                workspace_id=workspace_id,
                identity=identity,
                is_byok=is_byok,
                query_content=query_content,
                query_type=query_type,
                feedback_action=feedback_action,
                query_metadata=query_metadata,
                fork=fork,
                is_checkpoint_replay=is_checkpoint_replay,
                extra_run_metadata={
                    **origin_meta,
                    **carried,
                    **surface_stamp(
                        request,
                        prior_thread,
                        inherits_rules=turn_context.inherits_rules,
>>>>>>> upstream/main:src/server/handlers/chat/agent_run.py
                    ),
                    runs_in=home.moved_off,
                )
                # DALTON-HOOK(colleague-dispatch): promote to tail_turn_no_new_work when START lock re-check admitted a tail turn after revocation
                if getattr(run_handle, "tail_turn_no_new_work", False):
                    tail_turn_no_new_work = True
                    if isinstance(run_metadata, dict):
                        run_metadata["tail_turn_no_new_work"] = True
                upload_claims.mark_admitted()
                await comments.admitted()
        if not is_checkpoint_replay:
            logger.debug(
                f"[AGENT_CHAT] Run started: workspace_id={workspace_id} "
                f"thread_id={thread_id} query_type={query_type} "
                f"turn_index={run_handle.turn_index}"
            )

        if dispatched:
            # Durable receipt (v4 2.4c): the dispatch handler is priming this
            # generator and returns its 200 response only once the START txn
            # above has committed. The marker never reaches the SSE stream.
            yield DISPATCH_STARTED_MARKER

        await keep_named_model(thread_id, named_model)
        # DALTON-HOOK(automation-thread-model): persist automation turn's model onto conversation_threads on turn 0 when llm_model IS NULL and thread_strategy == 'new' (skipping fallback turns)
        from src.dalton.services.automation_thread_model import (
            remember_automation_thread_model,
        )

        await remember_automation_thread_model(
            thread_id=thread_id,
            request=request,
            effective_model=effective_model,
            run_metadata=run_metadata,
            from_server=from_server,
            is_shared=identity.shared,
            turn_index=run_handle.turn_index,
        )

        # =====================================================================
        # Token and Tool Tracking
        # =====================================================================

        token_callback, tool_tracker = init_tracking(thread_id)
        # Whatever servers are configured now, so calls left by one the
        # operator since turned off or removed are still charged; one indexed
        # probe when nothing is owed.
        await charge_owed(user_id, thread_id, workspace_id)

        # Runtime credit gate (None when platform gating is inactive): the
        # run's spend meter, lease, and refresher. Admission above is its
        # seed verdict; the stream wrapper below owns its lifetime.
        # DALTON-HOOK(budget-gate): seed unattended cash fallback flag/verdict (always bind local lease even when DALTON_BUDGET_GATE is off) and send daily admin notice
        from src.dalton.budget.gate import local_gate_enabled as _local_gate_enabled_fn
        from src.dalton.llm.unattended_fallback import is_unattended_turn as _is_unattended_turn_fn
        from src.dalton.settings import is_unattended_cash_fallback_enabled as _is_ucash_enabled_fn

        _ucash_enabled = _is_ucash_enabled_fn()
        _is_unattended_for_subagents = _is_unattended_turn_fn(
            request,
            run_metadata=run_metadata,
            from_service=from_server,
        )
        _ucash_info = getattr(config, "_dalton_unattended_cash_fallback", None)
        _ucash_dict = _ucash_info if isinstance(_ucash_info, dict) and _ucash_info else None
        _fb_meta = (run_metadata or {}).get("subscription_fallback") if isinstance(run_metadata, dict) else None
        _is_ucash_turn = bool(
            _ucash_enabled
            and (
                _ucash_dict is not None
                or (isinstance(_fb_meta, dict) and _fb_meta.get("cash_fallback") is True)
            )
        )
        _dormant_ucash_gate = bool(
            _ucash_enabled
            and not _is_ucash_turn
            and _is_unattended_for_subagents
            and not _local_gate_enabled_fn()
        )
        # DALTON-HOOK(budget-gate): propagate selected cash fallback model to credit gate and daily admin notice
        _ucash_selected_model = (
            (str(_ucash_dict.get("model_name") or "").strip() if _ucash_dict is not None else "")
            or (str(_fb_meta.get("fallback_model") or "").strip() if isinstance(_fb_meta, dict) else "")
            or (effective_model or "")
        )
        _ucash_gate_kwargs: dict[str, Any] = {}
        if _is_ucash_turn:
            _ucash_gate_kwargs["is_unattended_fallback"] = True
            if _ucash_selected_model:
                _ucash_gate_kwargs["unattended_fallback_model"] = _ucash_selected_model
            if _ucash_dict is not None and _ucash_dict.get("verdict") is not None:
                _ucash_gate_kwargs["initial_verdict"] = _ucash_dict.get("verdict")
        elif _dormant_ucash_gate:
            _ucash_gate_kwargs["dormant_until_cash_fallback"] = True
        credit_gate = build_run_credit_gate(
            identity.recorded_as,
            run_id,
            token_callback,
            tool_tracker,
            effective_model,
            is_byok=own_key,
            sender=user_id,
            **_ucash_gate_kwargs,
        )
        # DALTON-HOOK(budget-gate): notify primary admin once per day with selected cash fallback model
        if _is_ucash_turn:
            from src.dalton.llm.unattended_cash_fallback import (
                maybe_send_daily_admin_cash_fallback_notice,
            )

            _ucash_task_label = (
                str(_fb_meta.get("task_label") or "").strip() or None
                if isinstance(_fb_meta, dict)
                else None
            )
            asyncio.create_task(
                maybe_send_daily_admin_cash_fallback_notice(
                    subject_id=identity.recorded_as,
                    model_name=_ucash_selected_model,
                    task_label=_ucash_task_label,
                    thread_id=thread_id,
                    run_id=run_id,
                ),
                name=f"ucash-notice-{run_id[:8]}",
            )

        _mark_phase("db_setup")

        # =====================================================================
        # Session and Graph Setup
        # =====================================================================

        # Propagate fetch model override to tool context
        apply_fetch_override(config)

        _mark_phase("pre_session")

        sandbox_id = None

        # The turn's skill state, folded to one value so the acquire can tell
        # a warm sandbox its skills moved (upload/delete/disable) without any
        # extra read — the bundle behind these fields was already loaded by
        # the config resolve above.
        from src.server.services.user_skills import skills_delivery_signature

        skills_signature = skills_delivery_signature(
            config.user_skill_dir, config.disabled_skills | config.withheld_skills
        )

        # ``workspace_manager`` and ``needs_startup`` were resolved above for
        # the pre-steering stale-cancel hook. Reuse them — recomputing here
        # would race with a concurrent reconnect that could flip the state.
        #
        # The branch below emits an early "Starting workspace..." SSE pair so
        # the frontend can show a spinner instead of a silent wait. This is
        # broader than the old `ws_status == "stopped"` check — it also fires
        # on server-restart cold starts (workspace running in Daytona but no
        # session in memory). The extra "starting/ready" SSE pair is harmless.
        # DALTON-HOOK(colleague-dispatch): acquire workspace session under workspace owner B's identity
        # A cancel during the wait ends it here, on whichever worker the
        # cancel lands, rather than once the provider answers, and so does
        # this process's drain, which leaves the turn to the next process.
        turn_cause_name, turn_client = turn_cause(
            getattr(run_handle, "origin", None),
            platform=request.platform,
            delegated=bool(getattr(request, "origin_home_thread_id", None)),
        )
        if (placement := home.frame()) is not None:
            yield placement
        session = None
        async with contextlib.aclosing(
            acquire_session(
                manager,
                workspace_manager,
                thread_id=thread_id,
                run_id=run_id,
                workspace_id=workspace_id,
                runs_in=runs_in,
                user_id=user_id if identity.shared else workspace_owner_id,
                needs_startup=needs_startup,
                skills_signature=skills_signature,
                shared=identity.shared,
            )
        ) as acquiring:
            while True:
                # Each step under the turn's cause, which the acquire's tasks
                # copy in; no yield may sit inside the block.
                with computer_cause(turn_cause_name, client=turn_client):
                    try:
                        frame = await anext(acquiring)
                    except StopAsyncIteration:
                        break
                if isinstance(frame, str):
                    yield frame
                else:
                    session = frame

        _mark_phase("session")

        if route.role == "chief_of_staff":
            # Home is often the workspace whose turn recreated the sandbox,
            # and its agent reads and edits the other workspaces' folders.
            await workspace_manager.restore_sibling_folders(session, runs_in)

        # Fire-and-forget: update workspace activity (conditional SQL, skip if <60s)
        _fire_and_forget(
            update_workspace_activity(runs_in),
            name=f"update_activity_{runs_in[:8]}",
        )
        # A person's former memos are filed into their Drive wherever it is
        # reached: here for their agent, at the Drive's page for them.
        _fire_and_forget(former_memos.settle(user_id, runtime.store), name="former_memos")

        registry_store = BackgroundRegistryStore.get_instance()
        background_registry = await registry_store.get_or_create_registry(thread_id)

        # Stamp the current turn's run_id on the registry so newly-registered
        # subagents inherit it (spawned_run_id). The collector filters by this
        # to avoid claiming subagents that belong to prior turns.
        background_registry.current_run_id = run_id

        # Build graph with the workspace's session
        # Note: agent.md is injected by the runtime-context baseline middleware
        # on every model call, ensuring it's always the latest content.
        from src.packs import TurnIds, turn_inputs
        from src.server.services.thread_agent import AgentInputs
        from src.server.services.wakeups.cancel_notice import ThreadCancelNotices

        # The member's own context, on a shared turn they typed where it may
        # reach them.
        member_context = await member_context_for_turn(
            identity, request, written_by, own_profile,
            thread_id=thread_id, replaced_typed=replaced_typed,
        )
        # What shapes the prompt and the tools, read as a call between turns
        # reads it. Its project is resolved once and used three times: the
        # agent build mounts the workspace's memory off it, the post-turn
        # reconcile materialises that folder's skills, and the run's own task
        # binds it for the path layer.
        # DALTON-HOOK(colleague-dispatch): pass workspace_owner_id and tail_turn_no_new_work to agent build
        inputs = await AgentInputs.read(
            session,
            identity=identity,
            workspace_id=runs_in,
            thread_id=thread_id,
            role=route.role,
            user_profile=user_profile,
            workspace_owner_id=workspace_owner_id,
            acting_for=workspace_id,
            member_context=member_context,
            fork=prior_thread.fork,
        )
        project = inputs.project
        # One relay session per directly bound server, held for the run.
        direct_mcp = inputs.direct_mcp
        # A fork's first message: its scratchpad is seeded before the agent
        # reads it, the fork is titled after it, and its row says so.
        turn_context = await fork_start.begin(
            turn_context,
            sandbox=session.sandbox,
            layout=session.sandbox.workspace(project) if session.sandbox and project else None,
            scratchpad=config.feature_enabled("scratchpad"),
            thread_id=thread_id,
            user_id=user_id,
            message=user_input,
            timezone=request.timezone,
        )

        # DALTON-HOOK(chat-large-upload): ensure retained chat uploads exist on disk for future turns
        if session and session.sandbox:
            from src.dalton.services.chat_uploads import (
                ensure_workspace_chat_uploads_present,
            )

            await ensure_workspace_chat_uploads_present(
                workspace_id,
                session.sandbox,
                project=project,
            )

        # The user's other computers this turn's calls run on, which its end
        # backs up beside its own.
        reached_computers: set[str] = set()
<<<<<<< HEAD:src/server/handlers/chat/ptc_run.py
        # DALTON-HOOK(team-model-catalog): bind persisted turn snapshot across graph construction so
        # lazily built clients/middlewares honor snapshotted provider routes & parameters.
        from contextlib import nullcontext

        from src.dalton.services.team_model_catalog.snapshot import bind_catalog_snapshot

        # DALTON-HOOK(channel-deliverables): record verified DM turn deliverables on Write/Edit for own workspace
        from src.dalton.channel_deliverables import create_turn_deliverable_recorder

        _deliverable_work_dir: str | None = None
        if session and session.sandbox:
            if hasattr(session.sandbox, "workspace") and callable(
                session.sandbox.workspace
            ):
                _deliverable_work_dir = session.sandbox.workspace(project).workspace
            else:
                _deliverable_work_dir = getattr(
                    session.sandbox, "working_directory", None
                )
        deliverable_recorder = create_turn_deliverable_recorder(
            thread_id=thread_id,
            run_id=run_id,
            workspace_id=workspace_id,
            user_id=user_id,
            workspace_owner_id=workspace_owner_id,
            shared=bool(identity.shared),
            sandbox=session.sandbox if session else None,
            work_dir=_deliverable_work_dir,
=======
        agent_graph = await build_agent_graph_with_session(
            session=session,
            config=config,
            # Optional structural gate: builds the agent without
            # Task/TaskOutput. Task report-back turns don't set it (they
            # need TaskOutput to fetch the result); their re-announce
            # recursion is handled by the outbox's ledger arbitration.
            disable_subagents=bool(request.disable_subagents),
            operation_callback=None,
            # I2: the run's fenced session-bound saver when the WriterGuard
            # is active; the global pooled saver otherwise.
            checkpointer=run_handle.checkpointer,
            background_registry=background_registry,
            # I2 (2.4e): the guard doubles as the task-namespace fence —
            # each background subagent takes exclusive N(thread, task:id) on
            # the run's pinned session before it may write.
            namespace_owner=run_handle.guard,
            **inputs.build_kwargs(),
            part_inputs=turn_inputs(
                TurnIds(
                    user_id=user_id,
                    workspace_id=workspace_id,
                    thread_id=thread_id,
                    run_id=run_id,
                    turn_index=run_handle.turn_index,
                )
            ),
            turn_context=turn_context,
            # A port, not a value: the switch can flip mid-turn from any
            # worker, so the agent re-reads the row on every call.
            subagent_switch=partial(read_thread_subagents_allowed, thread_id),
            window_coverage=partial(
                runs_held, thread_id, start=ThreadStart.of(prior_thread.fork)
            ),
            cancel_notices=ThreadCancelNotices(thread_id, turn_context.tool_timezone),
            reached_computers=reached_computers,
>>>>>>> upstream/main:src/server/handlers/chat/agent_run.py
        )
        _graph_snap = getattr(run_handle, "catalog_snapshot", None)
        # DALTON-HOOK(dalton-tools): mount automation-only tools on automation turns, retries, and HITL resumes
        is_automation_turn = is_automation_tool_mount_turn(
            run_origin=getattr(run_handle, "origin", None),
            retried_origin=retried_origin,
            hitl_resume=bool(request.hitl_response),
            latest_attempt=prior.latest,
        )
        # DALTON-HOOK(colleague-dispatch): strip Task/schedule_wakeup on post-revocation tail turn
        with bind_catalog_snapshot(_graph_snap) if _graph_snap is not None else nullcontext():
            ptc_graph = await build_ptc_graph_with_session(
                session=session,
                config=config,
                # Optional structural gate: builds the agent without
                # Task/TaskOutput. Task report-back turns don't set it (they
                # need TaskOutput to fetch the result); their re-announce
                # recursion is handled by the outbox's ledger arbitration.
                disable_subagents=bool(request.disable_subagents),
                operation_callback=(
                    deliverable_recorder.on_file_operation
                    if deliverable_recorder is not None
                    else None
                ),
                # I2: the run's fenced session-bound saver when the WriterGuard
                # is active; the global pooled saver otherwise.
                checkpointer=run_handle.checkpointer,
                background_registry=background_registry,
                # I2 (2.4e): the guard doubles as the task-namespace fence —
                # each background subagent takes exclusive N(thread, task:id) on
                # the run's pinned session before it may write.
                namespace_owner=run_handle.guard,
                **inputs.build_kwargs(),
                **(
                    {"tail_turn_no_new_work": True}
                    if tail_turn_no_new_work
                    else {}
                ),
                is_automation_turn=is_automation_turn,  # DALTON-HOOK(dalton-tools)
                order_ledger=order_ledger_for_turn(
                    user_id=user_id,
                    workspace_id=workspace_id,
                    thread_id=thread_id,
                    run_id=run_id,
                    turn_index=run_handle.turn_index,
                ),
                turn_context=turn_context,
                # A port, not a value: the switch can flip mid-turn from any
                # worker, so the agent re-reads the row on every call.
                subagent_switch=partial(read_thread_subagents_allowed, thread_id),
                window_coverage=partial(
                    runs_held, thread_id, start=ThreadStart.of(prior_thread.fork)
                ),
                cancel_notices=ThreadCancelNotices(thread_id, turn_context.tool_timezone),
                reached_computers=reached_computers,
            )

        _mark_phase("graph_build")

        base_checkpoint_id = await turn_start_checkpoint_id(
            thread_id, request, getattr(agent_graph, "checkpointer", None)
        )
        on_claude_code = is_claude_code_model(effective_model)
        cancelled_calls = []
        if request.hitl_response and not request.checkpoint_id:
            # A Home thread the retired Flash agent ran may be waiting on a
            # step only Flash had, a thread Claude Code paused on one only its
            # graph runs, and a thread another model paused on one Claude
            # Code's graph lacks. A resume has no base: the route refused one
            # whose pause is off the branch, so the newest checkpoint is the
            # pause it answers.
            cancelled_calls = await cancel_tool_calls_it_lacks(
                agent_graph,
                thread_id,
                user_id=user_id,
                by_name=route.role == "chief_of_staff" and not on_claude_code,
                claude_code=on_claude_code,
            )
        elif request.set_aside_card_of:
            # A report-back past a question or approval the user left.
            cancelled_calls = await set_aside_card(
                agent_graph,
                thread_id,
                card_run_id=request.set_aside_card_of,
                run_id=run_id,
                user_id=user_id,
                claude_code=on_claude_code,
            )
        # Read where the turn starts, so an edit or a regenerate is briefed
        # on the history it runs from. The client shows the turn held while
        # one is written, as at a switch.
        handoff_brief = None
        if on_claude_code and (
            owed := await brief_owed_at(agent_graph, thread_id, request.checkpoint_id or base_checkpoint_id)
        ) is not None and (handoff_brief := await brief_kept_at_head(agent_graph, thread_id, owed)) is None:
            yield _turn_held({"status": "held", "reason": "brief"})
            handoff_brief = await brief_for_turn(
                owed, session, inputs, user_id=user_id, route=route, reader=effective_model
            )
            # DALTON-HOOK(agent-switch-model): brief written in-turn fulfills any pending switch handoff
            if prior_thread.pending_model_handoff is not None and handoff_brief is not None:
                from src.server.handlers.thread_model_handoff import (
                    clear_pending_handoff_after_brief,
                )

                await clear_pending_handoff_after_brief(
                    thread_id, prior_thread.pending_model_handoff
                )
            yield _turn_held({"status": "released"})

        if session.sandbox:
            sandbox_id = getattr(session.sandbox, "sandbox_id", None)

        messages = normalize_request_messages(request)
        # DALTON-HOOK(cos-verbatim-forward): capture pre-injection raw user text and attachment filenames before context reminders
        from src.dalton.cos_verbatim import capture_turn_verbatim_request

        turn_verbatim_request = capture_turn_verbatim_request(
            request=request,
            raw_messages=messages,
            turn_attachments=turn_attachments,
            from_server=from_server,
            is_checkpoint_replay=is_checkpoint_replay,
        )

        # =====================================================================
        # Skill Context Resolution (body injection happens in SkillsMiddleware)
        # =====================================================================
        # Resolve which skills this turn activates — from additional_context or a
        # leading /<command> in the message (stripped in place). The SKILL.md body
        # is injected by SkillsMiddleware at turn entry, which dedups against bodies
        # already live in the thread so a re-sent skill isn't pasted every turn.
        #
        # Only set on normal turns: HITL resumes and checkpoint replays carry no new
        # user message, so the middleware must not inject (mirrors the prior guard).
        if not request.hitl_response and not is_checkpoint_replay:
            skill_contexts = prepare_skill_contexts(
                messages,
                request,
                extra_commands=user_skill_commands(config),
                allowed_skills=turn_skill_names(config),
            )
        else:
            skill_contexts = None
        skill_dirs = (
            config.skills.local_skill_dirs()
            + ([config.user_skill_dir] if config.user_skill_dir else [])
            if skill_contexts
            else None
        )

        # Multimodal Context Injection
        # DALTON-HOOK(chat-large-upload): pass caller and workspace identity for verified chat_upload materialization
        messages = await attach_request_files(
            messages,
            turn_attachments,
            session,
            effective_model,
            config,
            project=project,
            user_id=user_id,
            workspace_id=workspace_id,
            is_existing_colleague_thread=(workspace_owner_id != str(user_id)),
            additional_context=(None if request.hitl_response else request.additional_context),
        )

        # Build input state or resume command
        if request.hitl_response:
            # Structured HITL resume payload.
            # Pydantic validates this into HITLResponse models, but LangChain's
            # HumanInTheLoopMiddleware expects plain dicts (subscriptable).
            resume_payload = serialize_hitl_response_map(
                request.hitl_response, escape=escape_unrecorded if identity.shared else None
            )
            input_state = Command(
                resume=resume_payload,
                # None for a resume that was not credit-paused, which is what
                # ``update`` defaults to anyway.
                update=await build_credit_resume_update(thread_id, run_id),
            )
            logger.info(
                f"[AGENT_RESUME] thread_id={thread_id} "
                f"hitl_response keys={list(request.hitl_response.keys())}"
            )
        elif is_checkpoint_replay:
            # Checkpoint replay/regenerate: no new messages, resume from checkpoint_id.
            # LangGraph will re-execute from the specified checkpoint state.
            input_state = None
            logger.info(
                f"[AGENT_REPLAY] thread_id={thread_id} "
                f"checkpoint_id={request.checkpoint_id} (regenerate/retry)"
            )
        else:
            input_state = {
                "messages": messages,
                "current_agent": "main",  # For FileOperationMiddleware SSE events
            }
            # Skill tools auto-load via SkillsMiddleware (sets loaded_skills in state).
        # A step another model's graph left is one Claude Code's cannot carry
        # on: the turn opens afresh on the history there, on the brief, as a
        # regenerate of a turn's start does, keeping a resume's update.
        if on_claude_code and not isinstance(input_state, dict) and await opens_afresh(
            agent_graph, thread_id, request.checkpoint_id
        ):
            resumed = input_state.update if isinstance(input_state, Command) else None
            input_state = {"messages": [], **(resumed or {})}

        # =====================================================================
        # Inline Context Injection (directive + widget + the packs')
        # =====================================================================
        # Each appends a <system-reminder> to the last user message, in order.
        # Widget image bytes ride MultimodalContext(type='image') above. The
        # target is None on HITL-resume / checkpoint-replay (input_state is a
        # Command / None there), so injection is skipped on those turns.
        directives = parse_directive_contexts(request.additional_context)
        inline_target = (
            input_state["messages"]
            if isinstance(input_state, dict) and input_state.get("messages")
            else None
        )
        # DALTON-HOOK(watchlist): inject allowed personal watchlist context inline reminder
        from src.dalton.watchlist.privacy import build_watchlist_context_reminder

        inject_inline_reminders(
            inline_target,
            [
                build_directive_reminder(directives),
                build_widget_context_reminder(widget_ctxs),
<<<<<<< HEAD:src/server/handlers/chat/ptc_run.py
                build_chart_selection_reminder(chart_selections),
                build_watchlist_context_reminder(request.additional_context),
=======
                *pack_added.reminders,
>>>>>>> upstream/main:src/server/handlers/chat/agent_run.py
            ],
        )

        if inline_target is not None and written_by is not None:
            written_by.stamp(inline_target)
        if inline_target is not None:
            stamp_send(inline_target, request.artifact_comments)

        # =====================================================================
        # Save user request to system thread directory (non-critical)
        # =====================================================================
        # Not in a shared workspace, where the folder is everyone's disk and
        # nothing reads the copy.
        if not request.hitl_response and session.sandbox and project and not identity.shared:
            short_id = thread_id[:8]
            try:
                # The project is passed explicitly: this runs on the request
                # task, before ``run_with_project`` binds the turn's, so there
                # is no bound project for the sandbox to resolve against.
                request_path = (
                    f"{session.sandbox.workspace(project).thread_dir(short_id)}"
                    "/request.md"
                )
                _fire_and_forget(
                    session.sandbox.awrite_file_text(request_path, user_input),
                    name=f"write_request_{short_id}",
                )
            except Exception:
                pass  # normalize_path is sync, can still throw

        # =====================================================================
        # LangSmith Tracing Configuration
        # =====================================================================

        # DALTON-HOOK(colleague-access): only engage cross-user analyst outbound guard when colleague sharing auth is enabled
        from src.dalton.settings import (
            is_dalton_sharing_auth_enabled as _is_colleague_sharing_auth_enabled,
        )

        # DALTON-HOOK(cos-verbatim-forward): reuse approval-bound dispatch payloads read during HITL validation (fallback to checkpointer only when absent)
        approved_dispatch_payloads: dict[str, Any] | None = None
        if request.hitl_response:
            from src.dalton.cos_verbatim import (
                COS_APPROVED_DISPATCH_PAYLOADS_CONFIG_KEY,
                COS_HITL_RESUME_CONFIG_KEY,
                load_approved_dispatch_payloads,
            )

            preloaded_payloads = getattr(request, "approved_dispatch_payloads", None)
            if preloaded_payloads is not None:
                approved_dispatch_payloads = preloaded_payloads
            else:
                approved_dispatch_payloads = await load_approved_dispatch_payloads(
                    getattr(ptc_graph, "checkpointer", None),
                    thread_id,
                    checkpoint_id=request.checkpoint_id or base_checkpoint_id,
                    hitl_response=request.hitl_response,
                )
        # DALTON-HOOK(personal-integrations): pre-seed thread personal privacy flag for LangSmith suppression on historical private threads
        from src.dalton.services.personal_integration_guard import (
            is_thread_personal_private,
        )

        thread_is_personal_private = await is_thread_personal_private(
            thread_id, meta=prior_thread
        )

        # DALTON-HOOK(quota-exhaustion): forward per-turn channel quota fallback controller and unattended turn marker for subagents & send_message
        _channel_quota_fallback = getattr(config, "_dalton_channel_quota_fallback", None)

        # DALTON-HOOK(colleague-dispatch): stamp turn_admitted_workspace_id and workspace_owner_id in configurable
        extra_configurable = {
            **(extra_configurable or {}),
            "turn_admitted_workspace_id": workspace_id,
            "workspace_owner_id": workspace_owner_id,
            "origin_channel": origin_channel,
            **(
                {"dalton_channel_quota_fallback": _channel_quota_fallback}
                if _channel_quota_fallback is not None
                else {}
            ),
            **({"dalton_unattended_turn": True} if _is_unattended_for_subagents else {}),
            **({"tail_turn_no_new_work": True} if tail_turn_no_new_work else {}),
            **(
                {"has_personal_integration_data": True}
                if thread_is_personal_private
                else {}
            ),
            # DALTON-HOOK(agent-switch-model): forward retried_origin into configurable for switch_thread_model
            **({"retried_origin": retried_origin} if retried_origin else {}),
            # DALTON-HOOK(colleague-access): forward agent_role and initial cross-user analyst outbound guard flag
            "agent_role": route.role,
            # DALTON-HOOK(cos-verbatim-forward): forward pre-injection raw user request (None when turn has no user text) and approved HITL dispatch payloads
            "cos_turn_verbatim_request": turn_verbatim_request,
            **(
                {
                    COS_HITL_RESUME_CONFIG_KEY: True,
                    COS_APPROVED_DISPATCH_PAYLOADS_CONFIG_KEY: approved_dispatch_payloads,
                }
                if request.hitl_response
                else {}
            ),
            **(
                {"colleague_outbound_blocked": True}
                if _is_colleague_sharing_auth_enabled()
                and route.role == "analyst"
                and workspace_owner_id
                and str(workspace_owner_id) != str(user_id)
                else {}
            ),
        }
        graph_config = build_graph_config(
            thread_id=thread_id,
            user_id=user_id,
            workspace_id=workspace_id,
            timezone_str=turn_context.tool_timezone,
            token_callback=token_callback,
            request=request,
            effective_model=effective_model,
            skill_contexts=skill_contexts,
            skill_dirs=skill_dirs,
            run_id=run_id,
            turn_index=run_handle.turn_index,
            surface=turn_surface(request, prior_thread),
            extra_configurable=extra_configurable,
            base_checkpoint_id=base_checkpoint_id,
            from_server=from_server,
<<<<<<< HEAD:src/server/handlers/chat/ptc_run.py
            unwatched=turn_context.unwatched,  # DALTON-HOOK(personal-integrations)
=======
            job_env=pack_added.job_env,
>>>>>>> upstream/main:src/server/handlers/chat/agent_run.py
        )
        # Propagate run_id to LangGraph via the top-level config key; it
        # lands on ExecutionInfo.run_id and CheckpointMetadata.run_id so
        # LangSmith / checkpoint inspection can correlate by this UUID.
        graph_config["run_id"] = run_id
        # DALTON-HOOK(chat-large-upload): pass verified project and session into deferred steer materialization
        if handoff_brief is not None:
            graph_config["configurable"][BRIEF_CONFIG_KEY] = handoff_brief
        steer_input_id = await open_with_steers_ahead(
            thread_id,
            run_id,
            request,
            input_state,
            project=project,
            session=session,
        )
        if steer_input_id:
            graph_config["configurable"]["steer_input_message_id"] = steer_input_id

        handler = RunSSEProducer(
            thread_id=thread_id,
            run_id=run_id,
            token_callback=token_callback,
            tool_tracker=tool_tracker,
            agent_config=config,
            turn_index=run_handle.turn_index,
            announced={
                **announced(query_metadata),
                **identity.announced(user_profile),
                **_announced_model(
                    effective_model,
                    run_effort(getattr(config, "llm_client", None), effective_model)
                    if effective_model
                    else None,
                ),
            },
        )

        # =====================================================================
        # Background Execution with Completion Callback
        # =====================================================================

        # ``manager`` was acquired at the top of this handler for the early
        # steering-routing check; reuse it here. ``cancel_stale_workflow``
        # already ran there so steering routed against live state.

        # Runs inside _finalize_run, before the terminal txn that records
        # what it captured.
        capture_artifacts = _artifact_hook(
            session, thread_id=thread_id, project=project
        )

        # Post-finalize side effects only (v4): the durable terminal write —
        # response row, usage, projection — already happened in BTM's
        # _finalize_run before this callback fires. A failure here is logged
        # by the caller and never changes the run's outcome.
        async def on_background_workflow_complete(task_info):
            # Report-back moved to the hook outbox (1.7): finalize
            # enqueues a durable report_back job, so a crash right here can
            # no longer drop the dispatch. This callback keeps only
            # best-effort sandbox housekeeping.

            # Post-completion sandbox housekeeping. Reconcile BEFORE the
            # backup — the reconcile mutates the skills ledger and dirs, and
            # the file backup should capture the converged state.
            ws_manager = WorkspaceManager.get_instance()
            if session and session.sandbox:
                # The run is terminal, so a settle may move the folder now: the
                # pass reads it under the folder hold, not from the turn start.
                # DALTON-HOOK(colleague-dispatch): reconcile skills under workspace owner B's identity
                await ws_manager.reconcile_skills_if_running(
                    runs_in,
                    route.owner_id if identity.shared else workspace_owner_id,
                    source="post_turn",
                )
            try:
                # Any project on the machine may have changed, not only this
                # one: the sweep finds which, and mirrors those.
                await ws_manager.backup_changed_projects(
                    runs_in, session=session
                )
                # DALTON-HOOK(knowledge-reconcile): detect direct edits after mirror backup
                # DALTON-HOOK(colleague-dispatch): pass storage_owner_id=workspace_owner_id and author user_id=user_id
                if workspace_id and user_id and not identity.shared:
                    from src.dalton.knowledge.reconcile import detect_direct_edits
                    asyncio.create_task(
                        detect_direct_edits(
                            str(workspace_id),
                            str(user_id),
                            storage_owner_id=str(workspace_owner_id),
                        )
                    )
            except Exception as e:
                logger.warning(
                    f"[AGENT_COMPLETE] file backup failed for {thread_id}: {e}"
                )
            # What the Chief of Staff wrote on another computer has no turn of
            # that computer's own to sweep it, so the mirror is owed until one
            # succeeds, as a command's end there owes it.
            for computer_id in sorted(reached_computers):
                await mirror_computer(computer_id)
            # A turn is what fills the shared disk, so its end is when the
            # reading the warning and the next turn's context rely on moves.
            if session and session.computer_id:
                await ws_manager.refresh_computer_disk(
                    session.computer_id,
                    min_age_s=TURN_MEASURE_MIN_INTERVAL_SECONDS,
                )

        # DALTON-HOOK(team-model-catalog): bind persisted turn effective_catalog_snapshot across
        # the entire background workflow task (LLM client rebuilds, MultimodalStripMiddleware, credit gate).
        from src.dalton.services.team_model_catalog.snapshot import (
            run_with_catalog_snapshot,
        )

        # Start workflow in background with event buffering
        await manager.start_run(
            thread_id=thread_id,
            run_id=run_id,
            # The project is bound outermost, in the run's own task: a graph
            # node runs in a task created from the caller's context, so a
            # ContextVar set inside the graph would not reach the next node.
<<<<<<< HEAD:src/server/handlers/chat/ptc_run.py
            workflow_generator=run_with_catalog_snapshot(
                getattr(run_handle, "catalog_snapshot", None),
                run_with_project(
                    project,
                    run_with_credit_gate(
                        credit_gate,
                        # A Mac the turn runs on stays out of idle sleep until the
                        # turn ends, between its calls as well as in them.
                        held_awake(
                            lambda: getattr(getattr(session, "sandbox", None), "runtime", None),
                            # Relay sessions for direct tools open and close with the
                            # run, in the run's task, not with this request's generator.
                            direct_mcp.drive(
                                handler.stream_workflow(
                                    graph=ptc_graph,
                                    input_state=input_state,
                                    config=graph_config,
                                    settled_results=cancelled_calls,
                                )
                            ),
=======
            workflow_generator=run_with_project(
                project,
                run_with_credit_gate(
                    credit_gate,
                    # A Mac the turn runs on stays out of idle sleep until the
                    # turn ends, between its calls as well as in them.
                    held_awake(
                        lambda: getattr(getattr(session, "sandbox", None), "runtime", None),
                        # Relay sessions for direct tools open and close with the
                        # run, in the run's task, not with this request's generator.
                        direct_mcp.drive(
                            handler.stream_workflow(
                                graph=agent_graph,
                                input_state=input_state,
                                config=graph_config,
                                settled_results=cancelled_calls,
                            )
>>>>>>> upstream/main:src/server/handlers/chat/agent_run.py
                        ),
                    ),
                ),
            ),
            metadata={
                "workspace_id": workspace_id,
                "runs_in": runs_in,
                "user_id": user_id,
                "recorded_as": identity.recorded_as,
                "sandbox_id": sandbox_id,
                "sandbox": session.sandbox if session else None,
                "started_at": datetime.now().isoformat(),
                "start_time": start_time,
                "is_byok": is_byok,
                "burst_slot_id": request.burst_slot_id,
                "locale": request.locale,
                "timezone": turn_context.tool_timezone,
                "handler": handler,
                "token_callback": token_callback,
                "run_handle": run_handle,
                "artifact_hook": capture_artifacts,
                # DALTON-HOOK(channel-deliverables): pass per-run deliverable recorder to finalization
                "deliverable_recorder": deliverable_recorder,
                # DALTON-HOOK(quota-exhaustion): pass per-turn channel quota fallback controller to finalization
                **(
                    {"channel_quota_fallback": _channel_quota_fallback}
                    if _channel_quota_fallback is not None
                    else {}
                ),
                # DALTON-HOOK(budget-gate): pass credit_gate to finalization so subagent-activated cash fallback model is persisted on the run
                **(
                    {"credit_gate": credit_gate}
                    if credit_gate is not None
                    else {}
                ),
            },
            completion_callback=on_background_workflow_complete,
            graph=agent_graph,
            # Manager owns burst slot release from registration on
            on_registered=scope.transfer_to_executor,
        )
        # Admission complete — release the lock so concurrent POSTs can
        # see the new RUNNING LocalRunExecution via ``wait_or_steer`` and route
        # to steering instead of contending here.
        scope.release_admission()

        _mark_phase("workflow_start")
        total_ms = (time.time() - start_time) * 1000
        phases = " ".join(f"{k}={v:.0f}ms" for k, v in _phase_times.items())
        llm_def = config.llm_definition
        model_tag = (
            f"{llm_def.provider}/{llm_def.model_id}"
            if llm_def
            else config.llm.name
            if config.llm
            else "unknown"
        )
        logger.info(
            f"[AGENT_TIMING] thread_id={thread_id} model={model_tag} total={total_ms:.0f}ms ({phases})"
        )

        # Attach phase timings as attributes on the active chat.turn span so
        # traces show the same breakdown the log line does, and emit one
        # histogram sample per phase so dashboards can render the breakdown.
        from opentelemetry import trace as _otel_trace

        _span = _otel_trace.get_current_span()
        if _span is not None and _span.is_recording():
            for _k, _v in _phase_times.items():
                _span.set_attribute(f"chat.turn.phase.{_k}_ms", _v)
            _span.set_attribute("chat.turn.total_ms", total_ms)
        # ``mode`` keeps tracing's turn label: a reader outside this process
        # matches it by exact value.
        for _k, _v in _phase_times.items():
            safe_record(chat_turn_phase_duration_ms, _v, {"phase": _k, "mode": "ptc"})

        # Stream-backed first-connect: read from workflow:stream:{tid}:{rid}
        # via XREAD BLOCK. The workflow runs as a fully detached background
        # task — disconnect cannot reach it.
        async for event in stream_from_log(thread_id, run_id, last_event_id=None):
            if setup_over is not None:
                setup_over.set()
            yield event

    except StoppedAwaitingComputer:
        status = await close_stopped_while_acquiring(
            scope, comments, manager, thread_id, run_id
        )
        if status:
            async for event in stream_from_log(thread_id, run_id, last_event_id=None):
                if setup_over is not None:
                    setup_over.set()
                yield event

    except (asyncio.CancelledError, GeneratorExit):
        if scope.slot_owned:
            logger.warning(
                f"[AGENT_CHAT] Generator cancelled before workflow started: "
                f"thread_id={thread_id} workspace_id={workspace_id}"
            )
            await scope.fail_open("client disconnected during setup")
            if comments is not None:
                await comments.run_never_began()
        else:
            logger.warning(
                f"[AGENT_CHAT] Generator cancelled (client disconnect?): "
                f"thread_id={thread_id} workspace_id={workspace_id}"
            )
        raise

    except Exception as e:
        # Pre-START on the dispatched path: the primer at the HTTP boundary
        # is still driving this generator, so admission/dedup failures must
        # surface raw as HTTP errors — never SSE frames into a stream whose
        # run was never dispatched (nothing durable exists yet).
        if dispatched and run_handle is None:
            raise
        # A firing refused for a drain never started: its executor hands it on.
        if isinstance(e, restart_drain.Draining):
            raise
        # A resend carries these comments again under a key of its own, so they
        # wait again before the frame asking for it goes out.
        if (
            comments is not None
            and scope.owned_run_handle is not None
            and needs_resend(pending_input_stamp(request))
        ):
            await comments.run_never_began()
        # =====================================================================
        # Error Recovery with Retry Logic
        # =====================================================================
        # The scope encodes ownership: its owned_run_handle is non-None only
        # while this generator still owns the run (pre-handoff). After
        # start_run, BTM's _finalize_run owns the terminal write and a
        # finalize here would race it.
        async for event in handle_workflow_error(
            e,
            thread_id=thread_id,
            user_id=user_id,
            workspace_id=workspace_id,
            handler=handler,
            token_callback=token_callback,
            scope=scope,
            start_time=start_time,
            request=request,
            is_byok=is_byok,
            turn_context=turn_context,
        ):
            yield event

        raise

    finally:
        # Backstop for any error path that bypassed the normal release
        # (e.g., exception before start_run); idempotent on the scope.
        scope.release_admission()


def _announced_model(name: str | None, effort: str | None = None) -> dict[str, str]:
    """The model a run starts on, named on its stream's first frame
    (its catalog name, and the name a reader is shown), so a client can say
    which model answered, and the reasoning level its client sends
    (``none`` is off), left out for a model with no levels."""
    if not name:
        return {}
    from src.llms.llm import LLM

    entry = LLM.get_model_config().get_model_config(name) or {}
    named = {"model": name, "model_name": entry.get("display_name") or name}
    return {**named, "reasoning_effort": effort} if effort else named
