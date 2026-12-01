"""Direct background-subagent dispatch outside the Task-tool call path.

The Task tool spawns subagents by intercepting its own tool calls
(``BackgroundSubagentMiddleware``). The workflow driver has no tool call to
intercept — it dispatches children directly against the same compiled
subagent graphs, through the same canonical writer spawn pipeline, so they
are indistinguishable from Task-tool subagents for model resolution, event
capture, collection, and billing.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import structlog
from langchain_core.messages import HumanMessage
from langgraph.types import Command

from ptc_agent.agent.limits import UNBOUNDED_RECURSION_LIMIT
from ptc_agent.agent.middleware.background_subagent.context import (
    current_background_agent_id,
    current_background_token_tracker,
    current_background_tool_call_id,
)
from ptc_agent.agent.middleware.background_subagent.registry import (
    BackgroundTask,
)
from ptc_agent.agent.middleware.background_subagent.spawn import (
    NamespaceUnfenced,
    SpawnError,
    TaskRunRefused,
    spawn_task_writer,
)
from ptc_agent.agent.middleware.background_subagent.subagent import (
    PARENT_RUN_STATE_KEYS,
    arun_subagent_streaming,
    return_command_with_state_update,
)

if TYPE_CHECKING:
    from ptc_agent.agent.middleware.background_subagent.middleware import (
        BackgroundSubagentMiddleware,
    )

logger = structlog.get_logger(__name__)

# The launching call's keys, which a dispatched child must not inherit.
# Direct dispatch reuses ONE captured config for every child. Detaching the
# child from the launcher's run is ``arun_subagent_streaming``'s job on both
# paths.
#
# - checkpoint_ns/checkpoint_id/checkpoint_map — the child owns its own
#   checkpoint namespace.
# - ``PARENT_RUN_STATE_KEYS`` — the launching run's resume and replay flags
#   and its scratchpad, dropped on the Task path too.
#
# The REMAINING ``__pregel_*`` internals (task_id, send/read, checkpointer,
# runtime) are deliberately kept: they mark the child run as nested, which
# is what makes LangGraph preserve the ``checkpoint_ns`` override — a
# non-nested run gets its ns reset to "" and would write checkpoints into
# the thread's ROOT namespace, which the writer guard refuses once the
# launching turn's session ends.
_DROPPED_CONFIGURABLE_KEYS = PARENT_RUN_STATE_KEYS | {
    "checkpoint_ns",
    "checkpoint_id",
    "checkpoint_map",
}

async def run_subagent_graph(
    subagent_graph: Any,
    *,
    prompt: str,
    parent_thread_id: str,
    task_id: str,
    subagent_type: str,
    registry: Any,
    tool_call_id: str,
    base_configurable: dict[str, Any] | None = None,
    task_run_id: str | None = None,
    time_limit: float | None = None,
) -> Command:
    """Invoke a compiled subagent graph directly and return the result Command.

    Mirrors the Task-tool init path: ``checkpoint_ns=f"task:{task_id}"`` under
    the parent thread, token-tracker callbacks read from the background
    ContextVar, streaming forwarded to the per-task registry buffer, and the
    final message extracted into a ToolMessage Command.
    """
    configurable = {
        k: v
        for k, v in (base_configurable or {}).items()
        if k not in _DROPPED_CONFIGURABLE_KEYS
    }
    configurable["thread_id"] = parent_thread_id
    configurable["checkpoint_ns"] = f"task:{task_id}"

    metadata: dict[str, Any] = {
        "subagent_type": subagent_type,
        "description": prompt[:200],
    }
    if task_run_id:
        # Same stamp the Task path's ``_subagent_run_metadata`` writes: every
        # checkpoint this run produces names its ledger row, which is the join
        # key replay's segment claim uses to attribute a task namespace's
        # rounds. Without it a dispatched child's segments fall back to
        # positional claiming and lose their per-run status.
        metadata["task_run_id"] = task_run_id

    config: dict[str, Any] = {
        "configurable": configurable,
        "metadata": metadata,
        # What Task-tool subagents inherit from the parent config.
        "recursion_limit": UNBOUNDED_RECURSION_LIMIT,
    }
    tracker = current_background_token_tracker.get(None)
    if tracker is not None:
        config["callbacks"] = [tracker]

    state = {"messages": [HumanMessage(content=prompt)]}
    result = await arun_subagent_streaming(
        subagent_graph,
        state,
        config,
        registry=registry,
        tool_call_id=tool_call_id,
        time_limit=time_limit,
    )
    return return_command_with_state_update(result, tool_call_id)


async def dispatch_background_subagent(
    mw: "BackgroundSubagentMiddleware",
    subagent_graphs: Mapping[str, Any],
    *,
    subagent_type: str,
    description: str,
    prompt: str,
    parent_thread_id: str,
    run_id: str | None,
    owner_task_id: str | None = None,
    tool_call_id: str | None = None,
    base_configurable: dict[str, Any] | None = None,
    time_limit: float | None = None,
    workflow_driver_run_id: str | None = None,  # DALTON-HOOK(budget)
    graph_on: Any = None,  # DALTON-HOOK(subagent-quota-fallback)
    model_override: Any = None,  # DALTON-HOOK(subagent-quota-fallback)
    subscription_pool_only: bool = False,  # DALTON-HOOK(subagent-quota-fallback)
    allow_quota_fallback: bool = True,  # DALTON-HOOK(subagent-quota-fallback)
) -> BackgroundTask:
    """Register and spawn a background subagent without a Task tool call.

    ``run_id`` stamps ``spawned_run_id`` (collector fencing + record run
    stamps); ``owner_task_id`` marks the child as workflow-owned so
    agent-facing aggregation (wait-all, notifications, TaskOutput's
    all-tasks view) skips it; ``time_limit`` caps the child's own clock at
    the time its owner gives it. Raises ``ValueError`` on an unknown
    ``subagent_type`` and ``SpawnError`` when admission was rejected
    or the writer could not be spawned.
    """
    if subagent_type not in subagent_graphs:
        available = ", ".join(sorted(subagent_graphs))
        raise ValueError(
            f"Unknown subagent type '{subagent_type}'. Available: {available}"
        )
    # Built on first use, so before anything is registered or admitted: a
    # build that raises must leave no run without a writer.
    # DALTON-HOOK(subagent-quota-fallback): allow workflow driver one-shot retry
    # on an explicit $0 subscription-pool fallback model.
    fallback_runs_on: Any = None
    quota_fallback_switched = False
    if model_override is not None and callable(graph_on):
        subagent_graph = graph_on(subagent_type, model_override)
        fallback_runs_on = model_override
    else:
        subagent_graph = subagent_graphs[subagent_type]

    # DALTON-HOOK(quota-exhaustion): refuse before registering/spawning when an
    # OAuth subscription model has an active Redis quota cooldown.
    raw_user = (base_configurable or {}).get("user_id")
    user_id = str(raw_user).strip() or None if raw_user is not None else None
    model_client_for = getattr(mw, "model_client_for", None)
    target_client = (
        getattr(model_override, "client", None)
        if model_override is not None
        else (
            model_client_for(subagent_type) if callable(model_client_for) else None
        )
    ) or getattr(subagent_graph, "default_model", None)
    check_quota_detail = getattr(mw, "check_dispatch_quota_detail", None)
    check_quota = getattr(mw, "check_dispatch_quota", None)
    quota_reason: str | None = None
    if model_override is not None:
        if target_client is not None:
            from ptc_agent.agent.middleware.model_resilience import (
                check_oauth_quota_cooldown_info,
            )

            quota_msg, quota_reason = await check_oauth_quota_cooldown_info(
                target_client,
                model_name=str(getattr(model_override, "name", "") or ""),
                user_id=user_id,
            )
        else:
            quota_msg = None
    elif callable(check_quota_detail) and "check_dispatch_quota" not in getattr(mw, "__dict__", {}):
        quota_msg, quota_reason = await check_quota_detail(
            subagent_type, user_id=user_id, client=target_client
        )
    elif callable(check_quota):
        quota_msg = await check_quota(
            subagent_type, user_id=user_id, client=target_client
        )
    elif target_client is not None:
        from ptc_agent.agent.middleware.model_resilience import (
            check_oauth_quota_cooldown_info,
        )

        quota_msg, quota_reason = await check_oauth_quota_cooldown_info(
            target_client, user_id=user_id
        )
    else:
        quota_msg = None
    if quota_msg:
        # DALTON-HOOK(subagent-quota-fallback): switch to the next usable model
        # in the authorized $0 subscription pool ONLY on explicit quota/balance
        # exhaustion (never on ordinary rate_limited throttling), at most once
        # per workflow child (shared with runtime quota retry in WorkflowDriver).
        if allow_quota_fallback and model_override is None and callable(graph_on):
            # DALTON-HOOK(subagent-quota-fallback): gate automatic subagent fallback behind Dalton feature flag
            from src.dalton.settings import is_dalton_enabled

            if not is_dalton_enabled():
                raise SpawnError(quota_msg)
            from src.dalton.llm.subagent_quota_fallback import (
                is_quota_fallback_eligible,
                resolve_subagent_quota_fallback,
            )

            if not is_quota_fallback_eligible(quota_reason, quota_msg):
                raise SpawnError(quota_msg)

            model_name_for = getattr(mw, "model_name_for", None)
            failed_model_name = (
                model_name_for(subagent_type) if callable(model_name_for) else ""
            )
            eff_pool_only = bool(subscription_pool_only or owner_task_id is not None)
            fallback_tm, err_msg = await resolve_subagent_quota_fallback(
                mw,
                subagent_type,
                failed_client=target_client,
                failed_model_name=failed_model_name,
                quota_msg=quota_msg,
                cooldown_reason=quota_reason,
                user_id=user_id,
                subscription_pool_only=eff_pool_only,
            )
            if fallback_tm is not None:
                subagent_graph = graph_on(subagent_type, fallback_tm)
                fallback_runs_on = fallback_tm
                quota_fallback_switched = True
            else:
                raise SpawnError(err_msg)
        else:
            raise SpawnError(quota_msg)

    tool_call_id = tool_call_id or f"dispatch-{uuid.uuid4().hex[:12]}"
    task = await mw.registry.register(
        tool_call_id=tool_call_id,
        description=description,
        prompt=prompt,
        subagent_type=subagent_type,
        run_id=run_id,
        owner_task_id=owner_task_id,
    )
    if fallback_runs_on is not None:  # DALTON-HOOK(subagent-quota-fallback)
        task.runs_on = fallback_runs_on
    if quota_fallback_switched:  # DALTON-HOOK(subagent-quota-fallback)
        task.quota_fallback_used = True

    # The entry is returned only on success, so a raise from here on leaves one
    # nobody can name — this id was minted above rather than handed in.
    # `discard_unstarted` refuses anything that settled some other way, which
    # is what keeps a stop mid-spawn registered for its guard drain.
    try:
        # The ledger row is what routes the child's captured events onto a live
        # v2 lane and puts it under scanner recovery. parent_run_id stays None:
        # report-back jobs are only enqueued for runs with a parent, and a
        # workflow child reports to its driver, never to the launching turn's
        # transcript.
        try:
            admitted = await mw.admit_task_run(
                task,
                cause="init",
                description=description,
                launch_tool_call_id=task.tool_call_id,
                parent_run_id=None,
                **(
                    {"workflow_driver_run_id": workflow_driver_run_id}
                    if workflow_driver_run_id
                    else {}
                ),  # DALTON-HOOK(budget)
            )
        except NamespaceUnfenced as refusal:
            task.mark_never_started(refusal.settle_reason)
            raise SpawnError(
                f"could not fence checkpoint namespace for {task.display_id}"
            ) from refusal
        except TaskRunRefused as refusal:
            task.mark_never_started(refusal.settle_reason)
            raise SpawnError(
                refusal.reason if refusal.whole
                else f"Error: could not start {task.display_id} — {refusal.reason}."
            ) from refusal
        task.task_run_id = admitted or None

        async def _dispatch_runner(_request: Any) -> Command:
            # Set inside the spawned task's context: the event-capture and
            # steering middleware attribute tool calls to the active background
            # task by reading these vars during graph execution.
            current_background_tool_call_id.set(task.tool_call_id)
            current_background_agent_id.set(task.agent_id)
            # DALTON-HOOK(workflow-check-draft-context): propagate workflow child
            # ownership onto RunnableConfig.configurable so tools (e.g. check_draft)
            # can detect workflow-dispatched subagents from runtime context.
            child_configurable = base_configurable
            if workflow_driver_run_id or owner_task_id:
                child_configurable = dict(base_configurable or {})
                if workflow_driver_run_id:
                    child_configurable["workflow_driver_run_id"] = workflow_driver_run_id
                if owner_task_id:
                    child_configurable["workflow_owner_task_id"] = owner_task_id
            return await run_subagent_graph(
                subagent_graph,
                prompt=prompt,
                parent_thread_id=parent_thread_id,
                task_id=task.task_id,
                subagent_type=subagent_type,
                registry=mw.registry,
                tool_call_id=task.tool_call_id,
                base_configurable=child_configurable,
                task_run_id=task.task_run_id,
                time_limit=time_limit,
            )

        await spawn_task_writer(
            mw,
            task,
            _dispatch_runner,
            prompt=prompt,
            label="Dispatched subagent",
            name=f"background_subagent_dispatch_{task.display_id}",
            action="dispatch",
        )
    except BaseException:
        await mw.registry.discard_unstarted(task.tool_call_id)
        raise

    logger.info(
        "Dispatched background subagent",
        task_id=task.task_id,
        display_id=task.display_id,
        subagent_type=subagent_type,
        owner_task_id=owner_task_id,
    )
    return task


class SubagentDispatcher:
    """Thread-bound handle for dispatching background subagents directly.

    Built in ``PTCAgent.create_agent`` from the ``SubAgentMiddleware``'s
    compiled graphs so direct dispatches run the exact graph instances the
    Task tool uses, and from the ``BackgroundSubagentMiddleware`` so they
    run through the same fence/spawn pipeline.
    """

    def __init__(
        self,
        middleware: "BackgroundSubagentMiddleware",
        subagent_graphs: Mapping[str, Any],
        thread_id: str,
        *,
        graph_on: Any = None,  # DALTON-HOOK(subagent-quota-fallback)
        subagent_tools: Mapping[str, frozenset[str]] | None = None,  # DALTON-HOOK(dalton-tools)
    ) -> None:
        self.middleware = middleware
        self.subagent_graphs = subagent_graphs
        self.thread_id = thread_id
        self._graph_on = graph_on  # DALTON-HOOK(subagent-quota-fallback)
        self.subagent_tools = (  # DALTON-HOOK(dalton-tools)
            {k: frozenset(v) for k, v in subagent_tools.items()}
            if subagent_tools is not None
            else None
        )

    @property
    def registry(self) -> Any:
        return self.middleware.registry

    @property
    def subagent_types(self) -> list[str]:
        return sorted(self.subagent_graphs)

    async def dispatch(
        self,
        *,
        subagent_type: str,
        description: str,
        prompt: str,
        run_id: str | None,
        owner_task_id: str | None = None,
        base_configurable: dict[str, Any] | None = None,
        time_limit: float | None = None,
        workflow_driver_run_id: str | None = None,  # DALTON-HOOK(budget)
        model_override: Any = None,  # DALTON-HOOK(subagent-quota-fallback)
        subscription_pool_only: bool = False,  # DALTON-HOOK(subagent-quota-fallback)
        allow_quota_fallback: bool = True,  # DALTON-HOOK(subagent-quota-fallback)
    ) -> BackgroundTask:
        return await dispatch_background_subagent(
            self.middleware,
            self.subagent_graphs,
            subagent_type=subagent_type,
            description=description,
            prompt=prompt,
            parent_thread_id=self.thread_id,
            run_id=run_id,
            owner_task_id=owner_task_id,
            base_configurable=base_configurable,
            time_limit=time_limit,
            workflow_driver_run_id=workflow_driver_run_id,  # DALTON-HOOK(budget)
            graph_on=self._graph_on,  # DALTON-HOOK(subagent-quota-fallback)
            model_override=model_override,  # DALTON-HOOK(subagent-quota-fallback)
            subscription_pool_only=subscription_pool_only,  # DALTON-HOOK(subagent-quota-fallback)
            allow_quota_fallback=allow_quota_fallback,  # DALTON-HOOK(subagent-quota-fallback)
        )
