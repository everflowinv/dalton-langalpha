"""Agent graph factory: builds per-conversation agents with dependency-injected session management."""

import asyncio
import logging
from collections.abc import Mapping
from typing import Any, Protocol, runtime_checkable

from harness.agent.agent import AgentBuilder
from harness.agent.middleware.runtime_context.epoch import Workspace
from harness.agent.parts import installed as installed_parts
from harness.agent.parts import merge_by_part
from harness.config import AgentConfig
from harness.core.session import Session

logger = logging.getLogger(__name__)


async def fetch_user_data_counts(user_id: str | None) -> dict[str, Any] | None:
    """The installed parts' counts for the static `<user_profile>` block,
    plus what the turn's calendar reads to resolve the user's key.

    Read per turn rather than through the cached profile: an edit they follow
    invalidates no cache, and what the turn derives from them has to follow
    the edit. Failure is non-fatal: returns None and the awareness block
    omits the counts line. With no part to read, a user's answer is an empty
    dict, which is a read that answered with nothing to count.
    """
    if not user_id:
        return None
    readers = [
        (part.name, part.user_data_counts)
        for part in installed_parts()
        if part.user_data_counts is not None
    ]
    try:
        answers = await asyncio.gather(*(read(user_id) for _, read in readers))
        for (name, _), answer in zip(readers, answers, strict=True):
            if not isinstance(answer, Mapping):
                raise TypeError(
                    f"the {name!r} agent part's counts read answered with "
                    f"{type(answer).__name__}, not a mapping"
                )
    except Exception:
        logger.warning("user-data counts fetch failed; awareness block will omit counts", exc_info=True)
        return None
    # Outside the failure handling: two parts counting one key is wiring,
    # not a read that did not answer.
    return merge_by_part(
        "count", ((name, answer) for (name, _), answer in zip(readers, answers, strict=True))
    )


@runtime_checkable
class SessionProvider(Protocol):
    """Dependency-injection boundary for session management (server, CLI, tests)."""

    async def get_or_create_session(
        self, conversation_id: str, sandbox_id: str | None = None
    ) -> Session:
        ...


async def build_agent_graph(
    conversation_id: str,
    config: AgentConfig,
    session_provider: SessionProvider,
    sandbox_id: str | None = None,
    operation_callback: Any | None = None,
    checkpointer: Any | None = None,
    background_registry: Any | None = None,
    store: Any | None = None,
    on_signed_url: Any | None = None,
    user_id: str | None = None,
    workspace: Workspace | None = None,
) -> Any:
    """Build a BackgroundSubagentOrchestrator for ``conversation_id``, acquiring a session via ``session_provider``.

    ``workspace`` is the folder's name and computer for the `<workspace>`
    block, which the caller reads; None gives the block neither.
    """
    logger.debug(f"Building agent graph for conversation: {conversation_id}")

    # Get session from provider
    session = await session_provider.get_or_create_session(
        conversation_id=conversation_id,
        sandbox_id=sandbox_id,
    )

    if not session.sandbox or not session.mcp_registry:
        raise RuntimeError(
            f"Failed to initialize session for conversation {conversation_id}"
        )

    builder, user_data_counts = await asyncio.gather(
        asyncio.to_thread(AgentBuilder, config),
        fetch_user_data_counts(user_id),
    )

    # DALTON-HOOK(team-memory-toggle): resolve per-turn Team Memory switch from Postgres; data map follows deployment/tier availability only
    from src.dalton.access_tiers import is_internal_tier
    from src.dalton.data_map import warm_turn_data_map
    from src.dalton.settings import get_dalton_settings, is_dalton_enabled  # DALTON-HOOK(research-writing)
    from src.dalton.sharing import resolve_turn_team_memory_enabled

    caller_tier: str | None = None
    if user_id:
        from src.dalton.access_tiers import get_user_tier

        caller_tier = await get_user_tier(user_id)

    team_memory_enabled = await resolve_turn_team_memory_enabled(
        role="analyst",
        workspace_id=conversation_id,
        user_id=user_id,
        user_tier=caller_tier,
    )
    conversations_available = bool(
        get_dalton_settings().conversations.enabled
        and (caller_tier is None or is_internal_tier(caller_tier))
    )

    # DALTON-HOOK(data-map): warm per-turn data map from Postgres daily cache (falls back to static unprobed map)
    # DALTON-HOOK(x-search-direct): the x_search line follows x_search.enabled.
    # DALTON-HOOK(research-source-access): omit external-unreadable research sources from <data_map> for external callers
    await warm_turn_data_map(
        search_api=getattr(config, "search_api", None),
        x_search_enabled=bool(getattr(config, "x_search_enabled", False)),
        team_memory_enabled=conversations_available,
        caller_tier=caller_tier,
    )

    # DALTON-HOOK(research-source-access): filter per-turn MCP registry & tool summary by caller tier
    from src.dalton.research_source_access import filter_mcp_registry_for_caller

    effective_mcp_registry, _mcp_filtered = await filter_mcp_registry_for_caller(
        session.mcp_registry,
        caller_tier=caller_tier,
        user_id=user_id,
    )
    effective_tool_summary = (
        None if _mcp_filtered else getattr(session, "mcp_tool_summary", None)
    )

    inner_agent = builder.build(
        sandbox=session.sandbox,
        mcp_registry=effective_mcp_registry,
        operation_callback=operation_callback,
        checkpointer=checkpointer,
        background_registry=background_registry,
        # session gives workspace-tier memory a real namespace.
        session=session,
        workspace=workspace,
        store=store,
        on_signed_url=on_signed_url,
        # A build with one account: the sender's own workspace.
        user_id=user_id,
        owner_id=user_id,
        user_data_counts=user_data_counts,
        tool_summary=effective_tool_summary,
        user_tier=caller_tier,  # DALTON-HOOK(dalton-tools)
        **(
            {"team_memory_enabled": True}
            if team_memory_enabled
            else {}
        ),  # DALTON-HOOK(team-memory-toggle)
        **(
            {"research_writing_enabled": True}
            if is_dalton_enabled()
            else {}
        ),  # DALTON-HOOK(research-writing)
    )

    logger.debug(
        f"Created agent for {conversation_id} "
        f"(checkpointer={'enabled' if checkpointer else 'disabled'})"
    )

    return inner_agent
