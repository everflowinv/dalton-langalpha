"""Dalton helpers for thread model switching, atomic Antigravity effort clear, and SSE broadcasts.

Keeps upstream ``src/server/services/llm/thread_model.py`` and
``src/server/app/threads/crud.py`` limited to thin ``DALTON-HOOK`` calls.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal
from uuid import uuid4

from fastapi import HTTPException

from src.dalton.database import model_switch as dalton_model_switch_db
from src.dalton.llm.antigravity_series import is_builtin_antigravity_variant
from src.dalton.turn_origin import TURN_SENDER_TOKEN_KEY
from src.server.contracts.turn_kinds import NOTIFICATION_QUERY_TYPES, RUN_ORIGIN_META
from src.server.database.conversation import threads_read, threads_write
from src.server.services.llm import logger, user_models
from src.server.services.llm.availability import model_resolves, raise_model_unavailable
from src.server.services.llm.config import saved_default_model, system_default_models


async def resolve_antigravity_effort_clear(
    user_id: str,
    model: str | None,
    *,
    model_pref: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when writing ``model`` must atomically clear ``reasoning_effort``.

    Built-in Antigravity variants encode reasoning effort in their model key
    (e.g. ``gemini-4-neon-low-oauth``). Leaving a stale standard
    ``reasoning_effort`` on the thread row causes subsequent turns that omit
    ``reasoning_effort`` to remap the variant (e.g. Low -> High).
    """
    if not model:
        return False
    pref: Mapping[str, Any] | None = model_pref
    if pref is None:
        from src.server.services.llm import user_models

        try:
            pref = await user_models.get_model_preference(user_id)
        except RuntimeError:
            pref = None
    return is_builtin_antigravity_variant(model, model_pref=pref)


async def apply_antigravity_effort_clear(
    user_id: str,
    model: str | None,
    updates: dict[str, Any],
    *,
    model_pref: Mapping[str, Any] | None = None,
) -> bool:
    """Atomically add ``reasoning_effort = None`` to ``updates`` when switching
    to a built-in Antigravity variant and ``reasoning_effort`` was not already
    supplied by the caller.

    Returns True when ``reasoning_effort`` was set to ``None`` for an
    Antigravity variant.
    """
    if "reasoning_effort" in updates:
        return False
    should_clear = await resolve_antigravity_effort_clear(
        user_id, model, model_pref=model_pref
    )
    if should_clear:
        updates["reasoning_effort"] = None
    return should_clear


def enforce_conditional_effort_clear_guard(
    updates: Mapping[str, Any],
    cas_guards: dict[str, Any],
) -> None:
    """Ensure any conditional PATCH that clears ``reasoning_effort`` guards it.

    Unconditional manual clicks have empty ``cas_guards`` and are untouched.
    When a background conditional PATCH (e.g. carrying ``expected_llm_model``)
    also writes ``reasoning_effort`` (including server-side Antigravity clear)
    without an explicit ``expected_reasoning_effort``, default the guard to
    ``None`` so a concurrent writer's non-null effort is never wiped silently.
    """
    if (
        cas_guards
        and "reasoning_effort" in updates
        and "expected_reasoning_effort" not in cas_guards
    ):
        cas_guards["expected_reasoning_effort"] = None


async def resolve_thread_row_effort_for_model(
    user_id: str,
    *,
    model: str | None,
    row_model: str | None,
    row_effort: str | None,
) -> str | None:
    """Decide whether a thread row's stored ``reasoning_effort`` applies to ``model``.

    When a request omits ``reasoning_effort``, never inherit the thread row's
    stored effort onto a different explicitly requested model (e.g. a queued
    message naming ``Neon Low`` or another standard model after another tab
    updated the thread row to ``gpt-6.2-sol`` + ``high``) or onto any built-in
    Antigravity variant (whose effort is encoded in the model key).
    """
    if row_effort is None:
        return None
    if model is not None and model != row_model:
        return None
    if model is not None and await resolve_antigravity_effort_clear(user_id, model):
        return None
    return row_effort


async def publish_thread_model_switch_events(
    *,
    user_id: str,
    thread_id: str,
    updated_thread: Mapping[str, Any],
    cleared_effort: bool,
) -> None:
    """Publish ``thread_model`` (and ``thread_tuning`` when effort was cleared)
    on the user's SSE lifecycle feed after a thread model switch commits."""
    from src.server.services.thread_feed import (
        publish_thread_model,
        publish_thread_tuning,
    )

    workspace_id = (
        str(updated_thread["workspace_id"])
        if updated_thread.get("workspace_id")
        else None
    )
    await publish_thread_model(
        user_id=user_id,
        thread_id=thread_id,
        workspace_id=workspace_id,
        llm_model=updated_thread.get("llm_model"),
    )
    if cleared_effort:
        await publish_thread_tuning(
            user_id=user_id,
            thread_id=thread_id,
            workspace_id=workspace_id,
            reasoning_effort=updated_thread.get("reasoning_effort"),
            fast_mode=updated_thread.get("fast_mode"),
        )


async def publish_remembered_thread_model(
    *,
    thread_id: str,
    llm_model: str,
) -> None:
    """Publish ``thread_model`` after ``remember_thread_llm_model`` commits a change.

    Reads the thread's owner and workspace metadata (skipping shared-workspace
    holder threads and gracefully no-oping when no DB pool is initialized in
    isolated unit tests) so other open tabs refresh their cached thread detail.
    """
    from src.server.database.conversation import threads_read
    from src.server.database.shared_workspaces import is_holder
    from src.server.services.thread_feed import publish_thread_model

    try:
        meta = await threads_read.get_thread_auth_meta(thread_id)
    except Exception:
        return
    if not isinstance(meta, Mapping):
        return
    user_id = meta.get("user_id")
    workspace_owner_id = meta.get("workspace_owner_id")
    if not user_id or is_holder(user_id) or is_holder(workspace_owner_id):
        return
    workspace_id = str(meta["workspace_id"]) if meta.get("workspace_id") else None
    await publish_thread_model(
        user_id=str(user_id),
        thread_id=thread_id,
        workspace_id=workspace_id,
        llm_model=llm_model,
    )


async def require_selectable_model(user_id: str, name: str) -> None:
    """Refuse a name that resolves to no model before a thread keeps it, so
    the failure lands on the pick rather than on every later turn.

    Credentials are left to the turn: a lapsed connection comes back, a model
    missing from the catalog does not.
    """
    pref = await user_models.get_model_preference(user_id)
    if not model_resolves(pref, name):
        raise_model_unavailable(name)


def effective_default_model(model_pref: dict) -> str | None:
    """The model a thread following the account default runs.

    The composer's rule and the one a turn runs on (``select_model``), so
    "threads still on the old default" means what the user saw on them.
    """
    return (
        saved_default_model(model_pref, "primary")
        or system_default_models().get("default_model")
        or None
    )


PENDING_MODEL_HANDOFF_KEY = "dalton_pending_model_handoff"
# Switches between two hand-offs are few; keep the most recent sources.
MAX_HANDOFF_CANDIDATE_MODELS = 8

HandoffOutcome = Literal["completed", "not_needed", "retryable_failure"]


def extract_pending_model_handoff(row: Any) -> dict[str, Any] | None:
    """Return the pending model-handoff marker dict from a thread row, or None."""
    if not isinstance(row, dict):
        return None
    pending = (row.get("metadata") or {}).get(PENDING_MODEL_HANDOFF_KEY)
    return pending if isinstance(pending, dict) else None


async def _read_latest_run_identity(
    thread_id: str,
) -> tuple[str | None, bool | None, str | None, bool]:
    """Return ``(latest_run_model, prev_system_only, latest_run_id, run_found)`` from one run row and its execution snapshot.

    ``prev_system_only`` is ``None`` when the execution snapshot could not be
    read, signalling handoff to re-read rather than locking in ``False``.
    """
    try:
        from src.dalton.services.automation_thread_model import (
            get_run_model_and_system_only,
        )
        from src.server.database.runs import lifecycle as _runs_lifecycle

        latest = await _runs_lifecycle.get_latest_attempt(thread_id)
    except RuntimeError as exc:
        # Only treat missing/unopened DB pool in isolated unit tests as no-run (False); real DB/timeout errors stay None
        err_msg = str(exc).lower()
        if "not initialized" in err_msg or "not open" in err_msg:
            return None, False, None, False
        logger.debug(
            "latest run read for model switch handoff check failed on thread %s",
            thread_id,
            exc_info=True,
        )
        return None, None, None, False
    except Exception:
        logger.debug(
            "latest run read for model switch handoff check failed on thread %s",
            thread_id,
            exc_info=True,
        )
        return None, None, None, False
    if not isinstance(latest, Mapping):
        return None, False, None, False
    latest_run_id = str(latest.get("conversation_response_id") or "").strip() or None
    # Derive model and system_only atomically from the same run row
    latest_model, prev_system_only = await get_run_model_and_system_only(latest)
    return latest_model, prev_system_only, latest_run_id, True


async def _read_run_system_only_by_id(run_id: str | None) -> bool | None:
    if not run_id:
        return None
    try:
        from src.dalton.services.automation_thread_model import (
            get_run_model_and_system_only,
        )

        _, sys_only = await get_run_model_and_system_only(
            {"conversation_response_id": str(run_id).strip()}
        )
        return sys_only
    except Exception:
        logger.debug(
            "running run system-only read failed for run_id %s",
            run_id,
            exc_info=True,
        )
        return None


@dataclass(frozen=True)
class ThreadModelSwitchPlan:
    """Validated plan before writing ``llm_model`` on ``conversation_threads``."""

    meta: dict[str, Any] | None
    workspace_id: str | None
    previous_model: str | None
    pending_previous_model: str | None
    model: str | None
    changed: bool
    pending_candidate_models: tuple[str, ...] = ()
    # (model, system_only) pairs and parallel run_ids captured from each run for deferred/immediate handoff (None means re-read at handoff)
    pending_candidate_sources: tuple[tuple[str, bool | None], ...] = ()
    pending_candidate_source_run_ids: tuple[str | None, ...] = ()
    source_system_only: bool | None = None
    source_run_id: str | None = None


@dataclass(frozen=True)
class ThreadModelSwitchResult:
    """Outcome of switching a thread's model and running or deferring hand-off."""

    thread: dict[str, Any] | None
    workspace_id: str | None
    previous_model: str | None
    model: str | None
    changed: bool
    brief_handoff: bool | None = None
    summary_handoff: bool | None = None


async def refuse_shared_workspace_thread(thread_id: str) -> dict[str, Any] | None:
    """Read the thread's auth meta; raise 403 ``shared_thread_setting`` when it
    sits in a shared workspace, whose model, reasoning effort and fast mode are
    chosen with each message."""
    from src.server.database.shared_workspaces import is_holder

    meta = await threads_read.get_thread_auth_meta(thread_id)
    if meta is not None and (
        is_holder(meta.get("user_id"))
        or is_holder(meta.get("workspace_owner_id"))
    ):
        raise HTTPException(
            status_code=403,
            detail={
                "type": "shared_thread_setting",
                "message": "In a shared workspace a thread's model and "
                "settings are chosen with each message.",
            },
        )
    return meta


async def prepare_thread_model_switch(
    user_id: str,
    thread_id: str,
    model: str | None,
    *,
    model_pref: dict[str, Any] | None = None,
    short_circuit_default: bool = False,
    running_model: str | None = None,
    running_run_id: str | None = None,
) -> ThreadModelSwitchPlan:
    """Validate ``model`` (None returns to account default) and workspace rules
    before persisting ``llm_model``.

    Uses workspace holder identity (``is_holder``) rather than
    ``conversation_threads.is_shared`` so publicly shared personal threads can
    still switch models while shared-workspace threads remain per-message.
    Short-circuits (``changed=False``) when the target matches the thread's
    current model, and — when ``short_circuit_default=True`` (tool entry) —
    when ``llm_model`` is NULL and ``model`` equals the active
    ``effective_default_model``. When ``llm_model`` is NULL, records the
    resolved default model ID as ``pending_previous_model``.
    """
    if model is not None:
        await require_selectable_model(user_id, model)

    meta = await refuse_shared_workspace_thread(thread_id)
    switched_from = meta.get("llm_model") if meta is not None else None
    ws_id = str(meta["workspace_id"]) if meta and meta.get("workspace_id") else None

    # Compare (model, system_only) against the latest run's actual model and execution flag so switching from a system-only execution to a same-named custom model still runs handoff
    latest_run_model, prev_system_only, latest_run_id, latest_run_found = (
        await _read_latest_run_identity(thread_id)
    )

    if (
        meta is not None
        # Require explicit False (no run or confirmed non-system-only); None on DB failure must not short-circuit
        and prev_system_only is False
        and switched_from == model
        and (latest_run_model is None or latest_run_model == model)
    ):
        return ThreadModelSwitchPlan(
            meta=meta,
            workspace_id=ws_id,
            previous_model=switched_from,
            pending_previous_model=switched_from,
            model=model,
            changed=False,
        )

    pref = model_pref
    resolved_default: str | None = None
    if switched_from is None:
        if pref is None:
            try:
                pref = await user_models.get_model_preference(user_id)
            except RuntimeError:
                # Unit tests that mock require_selectable_model without a DB pool
                # cannot read preferences to resolve the account default.
                pref = None
        resolved_default = effective_default_model(pref if isinstance(pref, dict) else {})

    if (
        short_circuit_default
        # Require explicit False so read failure (None) does not short-circuit default-model switches
        and prev_system_only is False
        and meta is not None
        and switched_from is None
        and model is not None
        and isinstance(pref, dict)
        and resolved_default == model
    ):
        return ThreadModelSwitchPlan(
            meta=meta,
            workspace_id=ws_id,
            previous_model=None,
            pending_previous_model=None,
            model=model,
            changed=False,
        )

    existing_pending = (meta.get("metadata") or {}).get(PENDING_MODEL_HANDOFF_KEY) if meta else None
    existing_prev = (
        existing_pending.get("previous_model")
        if isinstance(existing_pending, dict)
        else None
    )
    # Source of the hand-off, in order: an earlier marker, the thread's stored
    # model (a one-off automation override does not rewrite its summary), and only
    # for a thread that follows the account default, the model this turn was built
    # with (the default may have changed mid-turn) before the current default.
    if existing_prev is not None:
        pending_prev = existing_prev
    elif latest_run_model is not None:
        pending_prev = latest_run_model
    elif switched_from is not None:
        pending_prev = switched_from
    else:
        pending_prev = running_model or resolved_default
    # Every model that may have written the summary still owed a hand-off: an
    # earlier marker's candidates, this plan's source, and the model this turn was
    # built with (an automation override may have compacted with it). The hand-off
    # tries each, so none of them has to be guessed right.
    candidates: list[str] = []
    # Preserve per-run (model, system_only, run_id) candidate triples deduplicated by (model, system_only, run_id when system_only is None) so legacy False, newer True, and unresolved run_id candidates all survive
    candidate_source_triples: list[tuple[str, bool | None, str | None]] = []
    if isinstance(existing_pending, dict):
        listed_sources = existing_pending.get("candidate_sources")
        existing_source_models: set[str] = set()
        if isinstance(listed_sources, list):
            for entry in listed_sources:
                if isinstance(entry, dict) and entry.get("model"):
                    m_name = str(entry["model"])
                    raw_sys = entry.get("system_only")
                    sys_flag = None if raw_sys is None else bool(raw_sys)
                    raw_rid = entry.get("run_id")
                    entry_rid = (
                        str(raw_rid).strip()
                        if isinstance(raw_rid, str) and raw_rid.strip()
                        else None
                    )
                    candidate_source_triples.append((m_name, sys_flag, entry_rid))
                    existing_source_models.add(m_name)
        legacy_models: list[str] = []
        listed = existing_pending.get("candidate_models")
        if isinstance(listed, list):
            for m in listed:
                if m:
                    s = str(m)
                    candidates.append(s)
                    legacy_models.append(s)
        for key in ("previous_model", "alt_previous_model"):
            if existing_pending.get(key):
                s = str(existing_pending[key])
                candidates.append(s)
                legacy_models.append(s)
        # Any legacy candidate model lacking an entry in candidate_sources is non-system-only (False).
        for m in legacy_models:
            if m not in existing_source_models:
                candidate_source_triples.append((m, False, None))
    # Order candidates oldest -> newest (latest_run_model before running_model, without trailing switched_from)
    for m in (pending_prev, latest_run_model, running_model):
        if m:
            candidates.append(str(m))
    if latest_run_found and latest_run_model:
        candidate_source_triples.append(
            (str(latest_run_model), prev_system_only, latest_run_id)
        )
    if running_model:
        # Resolve running_model's flag from its own run_id (never borrow another run's prev_system_only; None triggers re-read at handoff)
        norm_running_run_id = (
            str(running_run_id).strip() or None if running_run_id else None
        )
        if norm_running_run_id and latest_run_id and norm_running_run_id == latest_run_id:
            running_sys_only: bool | None = prev_system_only
        elif norm_running_run_id:
            running_sys_only = await _read_run_system_only_by_id(norm_running_run_id)
        else:
            running_sys_only = None
        candidate_source_triples.append(
            (str(running_model), running_sys_only, norm_running_run_id)
        )
    if (
        not candidate_source_triples
        and pending_prev
        and (latest_run_found or prev_system_only is None)
    ):
        candidate_source_triples.append(
            (str(pending_prev), prev_system_only, latest_run_id)
        )
    seen: set[str] = set()
    unique = [m for m in candidates if not (m in seen or seen.add(m))]
    # Drop the oldest when full: the newest turn is the likeliest summary writer.
    pending_candidates = tuple(unique[-MAX_HANDOFF_CANDIDATE_MODELS:])
    seen_src: set[tuple[str, bool | None, str | None]] = set()
    unique_triples: list[tuple[str, bool | None, str | None]] = []
    for m_name, sys_flag, rid in candidate_source_triples:
        dedup_key = (m_name, sys_flag, rid if sys_flag is None else None)
        if dedup_key not in seen_src:
            seen_src.add(dedup_key)
            unique_triples.append((m_name, sys_flag, rid))
    trimmed_triples = unique_triples[-MAX_HANDOFF_CANDIDATE_MODELS:]
    pending_sources = tuple((m_name, sys_flag) for m_name, sys_flag, _ in trimmed_triples)
    pending_source_run_ids = tuple(rid for _, _, rid in trimmed_triples)

    # Attach per-run candidate_sources, parallel run_ids, source_system_only, and source_run_id onto the switch plan
    return ThreadModelSwitchPlan(
        meta=meta,
        workspace_id=ws_id,
        previous_model=switched_from,
        pending_previous_model=pending_prev,
        pending_candidate_models=pending_candidates,
        pending_candidate_sources=pending_sources,
        pending_candidate_source_run_ids=pending_source_run_ids,
        source_system_only=prev_system_only,
        source_run_id=latest_run_id,
        model=model,
        changed=True,
    )


_immediate_handoff_runner: (
    Callable[
        [str, str, str | None, ThreadModelSwitchPlan],
        Awaitable[tuple[bool | None, bool | None]],
    ]
    | None
) = None
_pending_handoff_runner: Callable[..., Awaitable[HandoffOutcome]] | None = None


def register_handoff_runners(
    *,
    immediate: Callable[
        [str, str, str | None, ThreadModelSwitchPlan],
        Awaitable[tuple[bool | None, bool | None]],
    ],
    pending: Callable[..., Awaitable[HandoffOutcome]],
) -> None:
    """Register handler-tier handoff executors without inverting tier imports."""
    global _immediate_handoff_runner, _pending_handoff_runner
    _immediate_handoff_runner = immediate
    _pending_handoff_runner = pending


@dataclass(frozen=True)
class PendingModelHandoffContext:
    """Validated pending model-switch marker context read from thread metadata."""

    user_id: str
    workspace_id: str | None
    previous_model: str | None
    current_model: str | None
    version: str | None
    candidate_models: tuple[str, ...] = ()
    # Per-run (model, system_only) pairs and parallel run_ids persisted at switch time (None means re-read at handoff)
    candidate_sources: tuple[tuple[str, bool | None], ...] = ()
    candidate_source_run_ids: tuple[str | None, ...] = ()


async def read_pending_model_handoff_context(
    thread_id: str,
    *,
    user_id: str | None = None,
) -> tuple[PendingModelHandoffContext | None, HandoffOutcome]:
    """Read and validate the thread's pending handoff marker."""
    from src.server.database.shared_workspaces import is_holder

    try:
        meta = await threads_read.get_thread_auth_meta(thread_id)
    except Exception:
        logger.warning(
            f"[handoff] thread {thread_id}: failed reading pending model handoff",
            exc_info=True,
        )
        return None, "retryable_failure"
    pending = (meta.get("metadata") or {}).get(PENDING_MODEL_HANDOFF_KEY) if meta else None
    if not isinstance(pending, dict):
        return None, "not_needed"

    version = pending.get("version") if isinstance(pending.get("version"), str) else None
    effective_user_id = user_id or pending.get("user_id") or meta.get("user_id")
    if is_holder(effective_user_id) and meta.get("workspace_owner_id"):
        effective_user_id = meta.get("workspace_owner_id")
    if not effective_user_id or is_holder(effective_user_id):
        logger.warning(
            f"[handoff] thread {thread_id}: cannot run pending handoff without owner user_id"
        )
        return None, "retryable_failure"

    workspace_id = str(meta["workspace_id"]) if meta.get("workspace_id") else None
    # Hydrate per-run (model, system_only) pairs and optional run_ids from pending marker
    raw_sources = pending.get("candidate_sources")
    parsed_sources_list: list[tuple[str, bool | None]] = []
    parsed_source_run_ids_list: list[str | None] = []
    if isinstance(raw_sources, list):
        for entry in raw_sources:
            if isinstance(entry, dict) and entry.get("model"):
                parsed_sources_list.append(
                    (
                        str(entry["model"]),
                        None if entry.get("system_only") is None else bool(entry.get("system_only")),
                    )
                )
                raw_rid = entry.get("run_id")
                parsed_source_run_ids_list.append(
                    str(raw_rid).strip()
                    if isinstance(raw_rid, str) and raw_rid.strip()
                    else None
                )
    parsed_sources = tuple(parsed_sources_list)
    parsed_source_run_ids = tuple(parsed_source_run_ids_list)
    return (
        PendingModelHandoffContext(
            user_id=effective_user_id,
            workspace_id=workspace_id,
            previous_model=pending.get("previous_model"),
            current_model=meta.get("llm_model"),
            version=version,
            candidate_models=tuple(
                str(m)
                for m in (
                    pending.get("candidate_models")
                    if isinstance(pending.get("candidate_models"), list)
                    else [pending.get("previous_model"), pending.get("alt_previous_model")]
                )
                if m
            ),
            candidate_sources=parsed_sources,
            candidate_source_run_ids=parsed_source_run_ids,
        ),
        "completed",
    )


def build_pending_model_handoff_marker(
    *,
    previous_model: str | None,
    user_id: str,
    version: str | None = None,
    candidate_models: tuple[str, ...] | list[str] = (),
    candidate_sources: tuple[tuple[str, bool | None], ...] | list[tuple[str, bool | None]] = (),
    candidate_source_run_ids: tuple[str | None, ...] | list[str | None] = (),
) -> dict[str, Any]:
    """Build a versioned pending-handoff metadata payload."""
    marker: dict[str, Any] = {
        "previous_model": previous_model,
        "user_id": user_id,
        "version": version or uuid4().hex,
    }
    if candidate_models:
        marker["candidate_models"] = list(candidate_models)
    # Store per-run (model, system_only) pairs and optional run_ids alongside candidate_models
    if candidate_sources:
        entries: list[dict[str, Any]] = []
        for idx, (model, sys_only) in enumerate(candidate_sources):
            if not model:
                continue
            entry: dict[str, Any] = {
                "model": str(model),
                "system_only": None if sys_only is None else bool(sys_only),
            }
            rid = (
                candidate_source_run_ids[idx]
                if idx < len(candidate_source_run_ids)
                else None
            )
            if rid:
                entry["run_id"] = str(rid).strip()
            entries.append(entry)
        marker["candidate_sources"] = entries
    return marker


async def clear_pending_model_handoff(
    thread_id: str,
    *,
    version: str | None,
) -> bool:
    """Clear ``PENDING_MODEL_HANDOFF_KEY`` only if its version matches ``version``."""
    return await dalton_model_switch_db.clear_thread_metadata_key(
        thread_id,
        PENDING_MODEL_HANDOFF_KEY,
        expected_version=version,
    )


def continued_run_of(request: Any, prior: Any) -> Mapping[str, Any] | None:
    """The run whose origin this turn keeps: the run a ``/retry`` names, or
    for an answer to a card or question the paused run, or an earlier answer's
    run that failed or was cancelled before taking it. That run is known by
    the ``retried_origin`` every answer's run records; another message that
    failed meanwhile has none, so the answer keeps no origin from it."""
    if getattr(request, "retry_of_run_id", None):
        return prior.retried
    latest = prior.latest
    if not getattr(request, "hitl_response", None) or not isinstance(latest, Mapping):
        return None
    status = latest.get("status")
    if status == "interrupted":
        return latest
    meta = latest.get("metadata")
    if (
        status in ("error", "cancelled")
        and isinstance(meta, Mapping)
        and meta.get("retried_origin")
    ):
        return latest
    return None


async def resolve_retried_turn_origin(
    thread_id: str,
    retried_run: Mapping[str, Any] | None,
) -> str | None:
    """Resolve the persisted origin of ``retried_run`` so ``/retry`` and a
    HITL resume keep non-user provenance (a token-sent turn reads as ``cli``)."""
    if not isinstance(retried_run, Mapping):
        return None
    meta = retried_run.get("metadata") or {}
    if isinstance(meta, Mapping):
        carried = meta.get("retried_origin")
        carried = carried if isinstance(carried, str) and carried else None
        # A carried non-user origin wins; a token that sent this run then wins
        # over a carried user origin (a web turn's card a PAT answered).
        if carried is not None and carried not in ("user", "turn"):
            return carried
        if meta.get(TURN_SENDER_TOKEN_KEY):
            return "cli"
        if carried is not None:
            return carried
        stamped = meta.get(RUN_ORIGIN_META)
        if stamped in ("automation", "report", "wakeup", "market_target"):
            return str(stamped)
        if meta.get("automation_id") or meta.get("automation_execution_id"):
            return "automation"
        qtype = meta.get("query_type")
        if qtype in NOTIFICATION_QUERY_TYPES:
            return str(qtype)
        raw_origin = meta.get("origin")
        if isinstance(raw_origin, Mapping) and raw_origin.get("type"):
            return str(raw_origin["type"])
        if isinstance(raw_origin, str) and raw_origin:
            return raw_origin
    turn_index = retried_run.get("turn_index")
    if turn_index is not None:
        from src.server.database.conversation.queries import get_query_at_turn

        try:
            query = await get_query_at_turn(thread_id, int(turn_index))
        except RuntimeError:
            query = None
        if isinstance(query, Mapping):
            qtype = query.get("type")
            if qtype in NOTIFICATION_QUERY_TYPES:
                return str(qtype)
            qmeta = query.get("metadata") or {}
            q_origin = qmeta.get("origin") if isinstance(qmeta, Mapping) else None
            if isinstance(q_origin, Mapping) and q_origin.get("type"):
                return str(q_origin["type"])
    stamped = meta.get(RUN_ORIGIN_META) if isinstance(meta, Mapping) else None
    return str(stamped) if isinstance(stamped, str) and stamped else "user"


async def run_pending_model_handoff(
    thread_id: str,
    *,
    user_id: str | None = None,
) -> HandoffOutcome:
    """Execute a deferred model-switch handoff via the registered handler runner."""
    # Accepted race: if post-turn handoff acquires T(thread) right before the next
    # message's begin_run, that message may get a retryable contention error rather
    # than wrapping upstream begin_run.
    if _pending_handoff_runner is None:
        return "not_needed"
    return await _pending_handoff_runner(thread_id, user_id=user_id)


async def run_pending_model_handoff_best_effort(thread_id: str) -> None:
    """Run deferred post-turn model handoff without ever failing turn lifecycle."""
    try:
        await run_pending_model_handoff(thread_id)
    except Exception:
        logger.warning(
            f"[RunCoordinator] deferred model handoff failed for thread={thread_id}",
            exc_info=True,
        )


async def switch_thread_model(
    user_id: str,
    thread_id: str,
    model: str | None,
    *,
    defer_handoff: bool = False,
    model_pref: dict[str, Any] | None = None,
    short_circuit_default: bool = False,
    running_model: str | None = None,
    running_run_id: str | None = None,
) -> ThreadModelSwitchResult:
    """Validate ``model`` (None returns to account default), persist
    ``llm_model`` on ``thread_id``, and either run hand-off immediately or
    atomically store a versioned ``PENDING_MODEL_HANDOFF_KEY`` marker.
    """
    plan = await prepare_thread_model_switch(
        user_id,
        thread_id,
        model,
        model_pref=model_pref,
        short_circuit_default=short_circuit_default,
        running_model=running_model,
        running_run_id=running_run_id,
    )
    if not plan.changed:
        return ThreadModelSwitchResult(
            thread=None,
            workspace_id=plan.workspace_id,
            previous_model=plan.previous_model,
            model=model,
            changed=False,
        )

    extra_fields: dict[str, Any] = {}
    clear_effort = await apply_antigravity_effort_clear(
        user_id, model, extra_fields, model_pref=model_pref
    )

    if defer_handoff:
        # Carry per-run (model, system_only) candidate pairs and parallel run_ids into the pending handoff marker
        marker = build_pending_model_handoff_marker(
            previous_model=plan.pending_previous_model,
            user_id=user_id,
            candidate_models=plan.pending_candidate_models,
            candidate_sources=plan.pending_candidate_sources,
            candidate_source_run_ids=plan.pending_candidate_source_run_ids,
        )
        updated_thread = await threads_write.update_thread_fields(
            thread_id,
            llm_model=model,
            metadata_merge={PENDING_MODEL_HANDOFF_KEY: marker},
            **extra_fields,
        )
        if not updated_thread:
            raise HTTPException(
                status_code=404, detail=f"Thread not found: {thread_id}"
            )
        workspace_id = (
            str(updated_thread["workspace_id"])
            if updated_thread.get("workspace_id")
            else None
        )
        await publish_thread_model_switch_events(
            user_id=user_id,
            thread_id=thread_id,
            updated_thread=updated_thread,
            cleared_effort=clear_effort,
        )
        return ThreadModelSwitchResult(
            thread=updated_thread,
            workspace_id=workspace_id,
            previous_model=plan.pending_previous_model,
            model=model,
            changed=True,
        )

    updated_thread = await threads_write.update_thread_fields(
        thread_id, llm_model=model, **extra_fields
    )
    if not updated_thread:
        raise HTTPException(
            status_code=404, detail=f"Thread not found: {thread_id}"
        )

    workspace_id = (
        str(updated_thread["workspace_id"])
        if updated_thread.get("workspace_id")
        else None
    )
    await publish_thread_model_switch_events(
        user_id=user_id,
        thread_id=thread_id,
        updated_thread=updated_thread,
        cleared_effort=clear_effort,
    )
    if _immediate_handoff_runner is None:
        logger.warning(
            f"[handoff] thread {thread_id}: immediate handoff runner not registered"
        )
        brief_handoff, summary_handoff = None, None
    else:
        brief_handoff, summary_handoff = await _immediate_handoff_runner(
            user_id, thread_id, workspace_id, plan
        )
    return ThreadModelSwitchResult(
        thread=updated_thread,
        workspace_id=workspace_id,
        previous_model=plan.previous_model,
        model=model,
        changed=True,
        brief_handoff=brief_handoff,
        summary_handoff=summary_handoff,
    )
