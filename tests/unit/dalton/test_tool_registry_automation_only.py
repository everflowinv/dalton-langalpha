"""Tests for automation-only Dalton tool registration and turn-origin gating."""

from __future__ import annotations

from contextlib import AsyncExitStack, ExitStack
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec, patch

import pytest

from harness.agent.agent import AgentBuilder
from src.server.services import agent_build as agent_build_mod
from harness.config.agent import AgentConfig
from harness.core.mcp_registry import MCPRegistry
from harness.core.sandbox.sandbox import Sandbox
from harness.core.session import Session
from src.dalton import access_tiers, research_source_access, sharing
from src.dalton.tools import (
    DALTON_TOOL_REGISTRY,
    DaltonToolRegistration,
    build_dalton_tools,
    is_automation_tool_mount_turn,
)
from src.server.contracts.turn_kinds import classify_origin
from src.server.database import conversation as conv_db
from src.server.database import user_vault_secrets
from src.server.database.conversation import threads_read
from src.server.database.runs import lifecycle as tl_db
from src.server.handlers import handoff_brief, thread_maintenance
from src.server.handlers.chat import agent_run as ptc_run, request_prep
from src.server.models.chat import (
    ChatMessage,
    ChatRequest,
    CommandReport,
    HITLDecision,
    HITLResponse,
    ThreadOrigin,
)
from src.server.services import (
    automation_delivery,
    automation_settlement,
    user_skills,
)
from src.packs.finance.pack import order_ledger_for_turn
from src.server.services.report_back.handoff import carry
from src.server.services.shared_workspaces import turn as turn_mod
from src.server.services.shared_workspaces.turn import TurnIdentity
from src.server.services.thread_agent import AgentInputs
from src.server.services.turn_runtime import TurnRoute
from src.server.services.wakeups import cancel_notice
from src.server.services.workspace_manager import WorkspaceManager

_ROLES = ("analyst", "chief_of_staff")

_EXPECTED_AUTOMATION_ONLY_IDS: frozenset[str] = frozenset(
    {
        "automation_report_tools",
        "market_digest_tools",
        "market_digest_output_tools",
        "ai_finance_inputs_tools",
        "ai_finance_signals_tools",
        "ai_finance_report_tools",
    }
)

_EXPECTED_AUTOMATION_ONLY_TOOL_NAMES: tuple[str, ...] = (
    "automation_report",
    "market_digest_inputs",
    "market_digest_output",
    "ai_finance_prepare",
    "ai_finance_read",
    "ai_finance_signals",
    "ai_finance_report",
)

_PTC = "src.server.handlers.chat.agent_run"


def test_tool_registry_automation_only_registration_flags() -> None:
    """Exactly the 6 automation-only groups carry automation_only=True; report_delivery and podcast_weekly stay interactive."""
    default_entry = DaltonToolRegistration(
        id="sample",
        module="src.dalton.tools.notify_tools",
        builder_name="create_notify_tools",
        tool_names=("dalton_notify_settings",),
        roles=frozenset({"analyst"}),
        min_tier="any",
        capability=None,
        description="sample",
    )
    assert default_entry.automation_only is False

    flagged_ids = {entry.id for entry in DALTON_TOOL_REGISTRY if entry.automation_only}
    assert flagged_ids == _EXPECTED_AUTOMATION_ONLY_IDS

    for interactive_id in ("report_delivery_tools", "podcast_weekly_tools"):
        entry = next(e for e in DALTON_TOOL_REGISTRY if e.id == interactive_id)
        assert entry.automation_only is False

    flagged_tool_names = tuple(
        name
        for entry in DALTON_TOOL_REGISTRY
        if entry.automation_only
        for name in entry.tool_names
    )
    assert flagged_tool_names == _EXPECTED_AUTOMATION_ONLY_TOOL_NAMES


@pytest.mark.parametrize("role", _ROLES)
@pytest.mark.parametrize("tier", ["internal", "admin", None])
def test_tool_registry_hides_automation_only_tools_in_normal_turns(
    role: str, tier: str | None
) -> None:
    """Normal turns omit the 7 automation-only tools while keeping interactive dalton_report_delivery and podcast_weekly_*."""
    default_names = [t.name for t in build_dalton_tools(role, user_tier=tier)]
    explicit_false_names = [
        t.name for t in build_dalton_tools(role, user_tier=tier, is_automation_turn=False)
    ]
    assert default_names == explicit_false_names

    mounted = set(default_names)
    assert not (mounted & set(_EXPECTED_AUTOMATION_ONLY_TOOL_NAMES))
    assert "dalton_report_delivery" in mounted
    assert {"podcast_weekly_read", "podcast_weekly_write"}.issubset(mounted)


@pytest.mark.parametrize("role", _ROLES)
@pytest.mark.parametrize("tier", ["internal", "admin", None])
def test_tool_registry_mounts_automation_only_tools_in_canonical_order(
    role: str, tier: str | None
) -> None:
    """Automation turns mount all 7 automation-only tools and preserve exact registry order."""
    normal_names = [t.name for t in build_dalton_tools(role, user_tier=tier)]
    auto_names = [
        t.name for t in build_dalton_tools(role, user_tier=tier, is_automation_turn=True)
    ]

    auto_only_set = set(_EXPECTED_AUTOMATION_ONLY_TOOL_NAMES)
    assert tuple(n for n in auto_names if n in auto_only_set) == _EXPECTED_AUTOMATION_ONLY_TOOL_NAMES
    assert [n for n in auto_names if n not in auto_only_set] == normal_names

    assert auto_names.index("dalton_notify_settings") < auto_names.index("automation_report")
    assert auto_names.index("automation_report") < auto_names.index("dalton_report_delivery")
    assert auto_names.index("dalton_report_delivery") < auto_names.index("market_digest_inputs")
    assert auto_names.index("ai_finance_report") < auto_names.index("podcast_weekly_read")
    assert auto_names.index("podcast_weekly_write") < auto_names.index("feishu_read")

    registry_index: dict[str, int] = {}
    idx = 0
    for entry in DALTON_TOOL_REGISTRY:
        if role not in entry.roles:
            continue
        for tname in entry.tool_names:
            if tname not in registry_index:
                registry_index[tname] = idx
                idx += 1
    assert auto_names == sorted(auto_names, key=lambda n: registry_index[n])


@pytest.mark.parametrize("role", _ROLES)
def test_tool_registry_external_tier_still_blocks_automation_only_tools(role: str) -> None:
    """External members never get automation-only tools even when is_automation_turn=True."""
    names = {
        t.name
        for t in build_dalton_tools(role, user_tier="external", is_automation_turn=True)
    }
    assert not (names & set(_EXPECTED_AUTOMATION_ONLY_TOOL_NAMES))


def test_is_automation_tool_mount_turn_predicate_edges() -> None:
    """Shared mount predicate covers live turns, retries, HITL resumes, and between-turn maintenance."""
    auto_attempt = {"status": "completed", "metadata": {"run_origin": "automation"}}
    interrupted_auto = {"status": "interrupted", "metadata": {"run_origin": "automation"}}
    interrupted_retry_auto = {"status": "interrupted", "metadata": {"retried_origin": "automation"}}
    interrupted_user = {"status": "interrupted", "metadata": {"run_origin": "turn"}}
    user_attempt = {"status": "completed", "metadata": {"run_origin": "turn"}}

    assert is_automation_tool_mount_turn(run_origin="automation") is True
    assert is_automation_tool_mount_turn(run_origin="turn", retried_origin="automation") is True
    assert is_automation_tool_mount_turn(
        run_origin="turn", hitl_resume=True, latest_attempt=interrupted_auto
    ) is True
    assert is_automation_tool_mount_turn(
        run_origin="turn", hitl_resume=True, latest_attempt=interrupted_retry_auto
    ) is True
    assert is_automation_tool_mount_turn(
        run_origin="turn", hitl_resume=True, latest_attempt=interrupted_user
    ) is False
    # Pre-existing interrupted 1st HITL resume carrying automation_source_execution_id (no automation_tool_mount).
    interrupted_source_exec = {
        "status": "interrupted",
        "metadata": {"run_origin": "turn", "automation_source_execution_id": "exec-1"},
    }
    interrupted_wakeup_source_exec = {
        "status": "interrupted",
        "metadata": {"run_origin": "wakeup", "automation_source_execution_id": "exec-1"},
    }
    assert is_automation_tool_mount_turn(
        run_origin="turn", hitl_resume=True, latest_attempt=interrupted_source_exec
    ) is True
    assert is_automation_tool_mount_turn(
        run_origin="turn", hitl_resume=True, latest_attempt=interrupted_wakeup_source_exec
    ) is False
    # Normal follow-up on a pinned automation thread must NOT mount automation-only tools.
    assert is_automation_tool_mount_turn(
        run_origin="turn", hitl_resume=False, latest_attempt=auto_attempt
    ) is False
    # Between-turn maintenance matches latest attempt.
    assert is_automation_tool_mount_turn(latest_attempt=auto_attempt, between_turns=True) is True
    assert is_automation_tool_mount_turn(latest_attempt=user_attempt, between_turns=True) is False
    assert is_automation_tool_mount_turn(latest_attempt=None, between_turns=True) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("is_automation_turn", [False, True])
async def test_graph_builder_forwards_explicit_is_automation_turn_to_create_agent(
    monkeypatch: pytest.MonkeyPatch,
    is_automation_turn: bool,
) -> None:
    """build_agent_graph_with_session explicitly passes is_automation_turn=True/False to AgentBuilder.create_agent."""
    captured_kwargs: dict[str, object] = {}

    def _capture_create_agent(*args, **kwargs):
        captured_kwargs.update(kwargs)
        return SimpleNamespace(agent="ok")

    ptc_agent_instance = create_autospec(AgentBuilder, instance=True)
    ptc_agent_instance.build.side_effect = _capture_create_agent

    sandbox = create_autospec(Sandbox, instance=True)
    sandbox.vault_secrets = {}
    mcp_registry = create_autospec(MCPRegistry, instance=True)
    session = create_autospec(Session, instance=True)
    session.sandbox = sandbox
    session.mcp_registry = mcp_registry
    session.mcp_tool_summary = "summary"
    session.note_agent_md_write = create_autospec(Session.note_agent_md_write)

    config = create_autospec(AgentConfig, instance=True)
    config.search_api = "gemini_grounding"
    config.x_search_enabled = False

    monkeypatch.setattr(
        agent_build_mod,
        "AgentBuilder",
        create_autospec(AgentBuilder, return_value=ptc_agent_instance),
    )
    monkeypatch.setattr(
        agent_build_mod,
        "fetch_user_data_counts",
        create_autospec(agent_build_mod.fetch_user_data_counts, return_value={}),
    )
    monkeypatch.setattr(
        agent_build_mod,
        "_read_workspace_naming",
        create_autospec(agent_build_mod._read_workspace_naming, return_value=None),
    )
    monkeypatch.setattr(
        agent_build_mod,
        "_read_harness_blocks",
        create_autospec(agent_build_mod._read_harness_blocks, return_value=({}, None)),
    )
    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(access_tiers.get_user_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        sharing,
        "resolve_turn_team_memory_enabled",
        create_autospec(sharing.resolve_turn_team_memory_enabled, return_value=False),
    )
    monkeypatch.setattr(
        user_vault_secrets,
        "get_user_secrets_decrypted",
        create_autospec(user_vault_secrets.get_user_secrets_decrypted, return_value={}),
    )
    monkeypatch.setattr(
        research_source_access,
        "filter_mcp_registry_for_caller",
        create_autospec(
            research_source_access.filter_mcp_registry_for_caller,
            return_value=(mcp_registry, False),
        ),
    )
    from src.dalton import data_map as data_map_mod

    monkeypatch.setattr(
        data_map_mod,
        "warm_turn_data_map",
        create_autospec(data_map_mod.warm_turn_data_map, return_value=None),
    )

    await agent_build_mod.build_agent_graph_with_session(
        session=session,
        config=config,
        user_id="user-1",
        owner_id="user-1",
        thread_id="thread-1",
        role="analyst",
        is_automation_turn=is_automation_turn,
    )

    assert "is_automation_turn" in captured_kwargs
    assert captured_kwargs["is_automation_turn"] is is_automation_turn


class _StopAfterGraphBuild(Exception):
    """Stop ptc_run right after build_agent_graph_with_session is called."""


async def _run_ptc_with_real_origin_classification(
    *,
    request: ChatRequest,
    prior: carry.PriorAttempt,
    from_server: bool = False,
    run_metadata: dict[str, Any] | None = None,
    extra_configurable: dict[str, Any] | None = None,
) -> tuple[dict[str, object], str]:
    """Run ``ptc_run.astream_agent_workflow`` using real ``classify_origin``, real ``carry.carried_firing``,
    and real ``resolve_retried_turn_origin``; return ``(graph_build_kwargs, classified_run_origin)``."""
    captured_graph_kwargs: dict[str, object] = {}
    classified_origins: list[str] = []
    persisted_run_metas: list[dict[str, Any]] = []

    async def _fake_begin_run(
        req,
        *,
        query_type: str | None = None,
        extra_run_metadata: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> Any:
        # Use the real classify_origin just as coordinator.start_run does:
        # retries write no query row (query=None -> query_type=None).
        effective_qtype = None if getattr(req, "retry_of_run_id", None) else query_type
        stamped_meta = dict(extra_run_metadata or {})
        origin = classify_origin(stamped_meta, effective_qtype)
        stamped_meta["run_origin"] = origin
        classified_origins.append(origin)
        persisted_run_metas.append(stamped_meta)
        return SimpleNamespace(
            turn_index=1,
            finalized=False,
            tail_turn_no_new_work=False,
            checkpointer=None,
            guard=None,
            origin=origin,
            catalog_snapshot=None,
        )

    async def _capture_graph_build(*args, **kwargs):
        captured_graph_kwargs.update(kwargs)
        raise _StopAfterGraphBuild()

    config = create_autospec(AgentConfig, instance=True)
    config.llm = SimpleNamespace(name="claude-test", fallback=[])
    config.llm_client = SimpleNamespace(metadata={})
    config.subagents = SimpleNamespace(enabled=False)
    config.claude_code_admitted = None
    config.claude_code = False
    config.user_skill_dir = None
    config.disabled_skills = set()
    config.withheld_skills = set()
    config.filesystem = SimpleNamespace(enabled_tools=None)
    config.feature_enabled.return_value = False

    session_mock = create_autospec(Session, instance=True)
    session_mock.sandbox = None
    ws_manager_instance = create_autospec(WorkspaceManager, instance=True)
    ws_manager_instance.has_ready_session.return_value = True
    ws_manager_instance.get_session_for_workspace.return_value = session_mock
    ws_manager_instance.restore_sibling_folders.return_value = None

    ws_manager_cls = create_autospec(WorkspaceManager)
    ws_manager_cls.get_instance.return_value = ws_manager_instance

    registry_store_instance = create_autospec(
        ptc_run.BackgroundRegistryStore,
        instance=True,
    )
    registry_store_instance.get_or_create_registry.return_value = SimpleNamespace()
    registry_store_cls = create_autospec(ptc_run.BackgroundRegistryStore)
    registry_store_cls.get_instance.return_value = registry_store_instance

    setup_mock = SimpleNamespace(
        agent_config=SimpleNamespace(
            tool_exposure_mode="ptc",
            enabled_tools=None,
            subagents=SimpleNamespace(enabled=False),
        ),
        store=None,
    )
    inputs_mock = create_autospec(AgentInputs, instance=True)
    inputs_mock.project = SimpleNamespace(workspace_root="/tmp/ws")
    inputs_mock.direct_mcp = None
    inputs_mock.build_kwargs.return_value = {}

    with ExitStack() as stack:
        for attr, fake in [
            ("runtime", setup_mock),
            ("WorkspaceManager", ws_manager_cls),
            ("BackgroundRegistryStore", registry_store_cls),
            (
                "ensure_thread",
                create_autospec(
                    ptc_run.ensure_thread, return_value=request_prep.PriorThread()
                ),
            ),
            (
                "wait_or_steer",
                create_autospec(ptc_run.wait_or_steer, return_value=(True, None)),
            ),
            (
                "read_disk_notice",
                create_autospec(ptc_run.read_disk_notice, return_value=(None, False)),
            ),
            (
                "_resolve_fork",
                create_autospec(
                    ptc_run._resolve_fork,
                    return_value=(request.query_type or "initial", None),
                ),
            ),
            (
                "_resolve_origin_meta",
                create_autospec(ptc_run._resolve_origin_meta, return_value={}),
            ),
            (
                "begin_run",
                create_autospec(ptc_run.begin_run, side_effect=_fake_begin_run),
            ),
            (
                "keep_named_model",
                create_autospec(ptc_run.keep_named_model, return_value=None),
            ),
            (
                "init_tracking",
                create_autospec(
                    ptc_run.init_tracking, return_value=(object(), object())
                ),
            ),
            (
                "build_run_credit_gate",
                create_autospec(ptc_run.build_run_credit_gate, return_value=None),
            ),
            (
                "apply_fetch_override",
                create_autospec(ptc_run.apply_fetch_override, return_value=None),
            ),
            (
                "update_workspace_activity",
                create_autospec(ptc_run.update_workspace_activity, return_value=None),
            ),
            (
                "build_agent_graph_with_session",
                create_autospec(
                    ptc_run.build_agent_graph_with_session,
                    side_effect=_capture_graph_build,
                ),
            ),
            (
                "_fire_and_forget",
                create_autospec(
                    ptc_run._fire_and_forget,
                    side_effect=lambda coro, **_kw: coro.close()
                    if hasattr(coro, "close")
                    else None,
                ),
            ),
        ]:
            stack.enter_context(patch(f"{_PTC}.{attr}", fake))

        # Only patch DB read `prior_attempt`; leave `carry.carried_firing`,
        # `classify_origin`, and `resolve_retried_turn_origin` REAL.
        stack.enter_context(
            patch.object(
                carry,
                "prior_attempt",
                create_autospec(carry.prior_attempt, return_value=prior),
            )
        )
        stack.enter_context(
            patch.object(
                carry,
                "carried_unwatched",
                create_autospec(carry.carried_unwatched, return_value=None),
            )
        )
        stack.enter_context(
            patch.object(
                carry,
                "carried_pair",
                create_autospec(carry.carried_pair, return_value={}),
            )
        )
        stack.enter_context(
            patch.object(
                carry,
                "carried_delivery",
                create_autospec(carry.carried_delivery, return_value=None),
            )
        )
        stack.enter_context(
            patch.object(
                automation_settlement,
                "take_over_firing",
                create_autospec(automation_settlement.take_over_firing, return_value=None),
            )
        )
        stack.enter_context(
            patch.object(
                automation_delivery,
                "delivery_of_turn",
                create_autospec(automation_delivery.delivery_of_turn, return_value=None),
            )
        )
        stack.enter_context(
            patch.object(
                automation_delivery,
                "turn_metadata",
                create_autospec(automation_delivery.turn_metadata, return_value={}),
            )
        )
        stack.enter_context(
            patch.object(
                user_skills,
                "skills_delivery_signature",
                create_autospec(user_skills.skills_delivery_signature, return_value="sig"),
            )
        )
        stack.enter_context(
            patch.object(
                AgentInputs,
                "read",
                create_autospec(AgentInputs.read, return_value=inputs_mock),
            )
        )
        stack.enter_context(
            patch(
                "src.packs.finance.pack.order_ledger_for_turn",
                create_autospec(order_ledger_for_turn, return_value=None),
            )
        )
        stack.enter_context(
            patch.object(
                cancel_notice,
                "ThreadCancelNotices",
                create_autospec(cancel_notice.ThreadCancelNotices),
            )
        )
        stack.enter_context(
            patch.object(
                turn_mod,
                "get_user_profile_for_prompt",
                create_autospec(turn_mod.get_user_profile_for_prompt, return_value=None),
            )
        )
        stack.enter_context(
            patch(
                f"{_PTC}.retried_on_its_surface",
                create_autospec(
                    ptc_run.retried_on_its_surface,
                    side_effect=lambda req: (req, False),
                ),
            )
        )

        identity = TurnIdentity("user-1", "user-1", "user-1")
        route = TurnRoute("ws-1", "analyst", "user-1")

        gen = ptc_run.astream_agent_workflow(
            request=request,
            thread_id="thread-1",
            run_id="run-1",
            user_input="run",
            user_id="user-1",
            route=route,
            identity=identity,
            config=config,
            from_server=from_server,
            run_metadata=run_metadata,
            extra_configurable=extra_configurable,
        )
        try:
            async for _ in gen:
                pass
        except _StopAfterGraphBuild:
            pass
        finally:
            await gen.aclose()

    assert captured_graph_kwargs
    assert len(classified_origins) == 1
    captured_graph_kwargs["_persisted_run_meta"] = persisted_run_metas[0]
    return captured_graph_kwargs, classified_origins[0]


@pytest.mark.asyncio
async def test_ptc_run_real_classification_scheduled_automation_turn() -> None:
    """定时触发: real classify_origin -> 'automation', explicit is_automation_turn=True."""
    request = ChatRequest(
        workspace_id="ws-1",
        messages=[ChatMessage(role="user", content="run daily digest")],
        origin=ThreadOrigin(type="automation", id="auto-1", name="Digest"),
        timezone="UTC",
        locale="en-US",
    )
    graph_kwargs, origin = await _run_ptc_with_real_origin_classification(
        request=request,
        prior=carry.PriorAttempt(latest=None, retried=None),
        from_server=True,
        run_metadata={
            "automation_execution_id": "exec-1",
            "automation_id": "auto-1",
        },
        extra_configurable={"automation_execution_id": "exec-1"},
    )
    assert origin == "automation"
    assert "is_automation_turn" in graph_kwargs
    assert graph_kwargs["is_automation_turn"] is True


@pytest.mark.asyncio
async def test_ptc_run_real_classification_manual_retry_of_failed_automation() -> None:
    """失败后手动重试: DB run_origin stays 'turn', but retried_origin=='automation' mounts automation tools."""
    request = ChatRequest(
        workspace_id="ws-1",
        messages=[],
        retry_of_run_id="run-failed-1",
        timezone="UTC",
        locale="en-US",
    )
    failed_automation_run = {
        "conversation_response_id": "run-failed-1",
        "status": "error",
        "turn_index": 0,
        "metadata": {
            "run_origin": "automation",
            "automation_id": "auto-1",
            "automation_execution_id": "exec-1",
        },
    }
    graph_kwargs, origin = await _run_ptc_with_real_origin_classification(
        request=request,
        prior=carry.PriorAttempt(
            latest=failed_automation_run,
            retried=failed_automation_run,
        ),
        from_server=False,
    )
    # run_origin classification in START is unchanged ('turn'), while mount flag is True.
    assert origin == "turn"
    assert "is_automation_turn" in graph_kwargs
    assert graph_kwargs["is_automation_turn"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("interrupted_origin", "expected_mount"),
    [
        ("automation", True),
        ("turn", False),
    ],
)
async def test_ptc_run_real_classification_hitl_resume(
    interrupted_origin: str,
    expected_mount: bool,
) -> None:
    """审批续跑: resuming an interrupted automation turn mounts automation tools; normal HITL resume does not."""
    request = ChatRequest(
        workspace_id="ws-1",
        messages=[],
        hitl_response={
            "interrupt-1": HITLResponse(decisions=[HITLDecision(type="approve")])
        },
        timezone="UTC",
        locale="en-US",
    )
    interrupted_run = {
        "conversation_response_id": "run-int-1",
        "status": "interrupted",
        "turn_index": 0,
        "metadata": {"run_origin": interrupted_origin},
    }
    graph_kwargs, origin = await _run_ptc_with_real_origin_classification(
        request=request,
        prior=carry.PriorAttempt(latest=interrupted_run, retried=None),
        from_server=False,
    )
    assert origin == "turn"
    assert "is_automation_turn" in graph_kwargs
    assert graph_kwargs["is_automation_turn"] is expected_mount


@pytest.mark.asyncio
async def test_ptc_run_real_classification_consecutive_hitl_resumes_preserve_automation_tools() -> None:
    """连续两次审批续跑: 真实 classify_origin 均归为 'turn'，但首次和第二次审批续跑都保持 is_automation_turn=True."""
    hitl_request = ChatRequest(
        workspace_id="ws-1",
        messages=[],
        hitl_response={
            "interrupt-1": HITLResponse(decisions=[HITLDecision(type="approve")])
        },
        timezone="UTC",
        locale="en-US",
    )
    # 原始自动任务运行在第一次审批处中断
    initial_interrupted_automation = {
        "conversation_response_id": "run-auto-0",
        "status": "interrupted",
        "turn_index": 0,
        "metadata": {
            "run_origin": "automation",
            "automation_id": "auto-1",
            "automation_execution_id": "exec-1",
        },
    }

    # 第 1 次审批续跑（通过 messaging.py 带入 automation_source_execution_id，且不改 run_origin 分类）
    first_kwargs, first_origin = await _run_ptc_with_real_origin_classification(
        request=hitl_request,
        prior=carry.PriorAttempt(latest=initial_interrupted_automation, retried=None),
        from_server=False,
        run_metadata={"automation_source_execution_id": "exec-1"},
    )
    assert first_origin == "turn"
    assert first_kwargs["is_automation_turn"] is True

    # 第 1 次续跑再次在审批处中断，使用真实落库 metadata 作为第 2 次续跑的 prior.latest
    first_resume_persisted_meta = first_kwargs["_persisted_run_meta"]
    assert isinstance(first_resume_persisted_meta, dict)
    assert first_resume_persisted_meta["run_origin"] == "turn"
    first_resume_interrupted = {
        "conversation_response_id": "run-resume-1",
        "status": "interrupted",
        "turn_index": 1,
        "metadata": first_resume_persisted_meta,
    }

    second_hitl_request = ChatRequest(
        workspace_id="ws-1",
        messages=[],
        hitl_response={
            "interrupt-2": HITLResponse(decisions=[HITLDecision(type="approve")])
        },
        timezone="UTC",
        locale="en-US",
    )
    second_kwargs, second_origin = await _run_ptc_with_real_origin_classification(
        request=second_hitl_request,
        prior=carry.PriorAttempt(latest=first_resume_interrupted, retried=None),
        from_server=False,
    )
    assert second_origin == "turn"
    assert "is_automation_turn" in second_kwargs
    assert second_kwargs["is_automation_turn"] is True

    # 即使第 1 次续跑未走 messaging.py（无 automation_source_execution_id），第 2 次续跑仍能沿链挂上工具
    first_no_src_kwargs, first_no_src_origin = await _run_ptc_with_real_origin_classification(
        request=hitl_request,
        prior=carry.PriorAttempt(latest=initial_interrupted_automation, retried=None),
        from_server=False,
        run_metadata=None,
    )
    assert first_no_src_origin == "turn"
    assert first_no_src_kwargs["is_automation_turn"] is True
    first_no_src_interrupted = {
        "conversation_response_id": "run-resume-1b",
        "status": "interrupted",
        "turn_index": 1,
        "metadata": first_no_src_kwargs["_persisted_run_meta"],
    }
    second_no_src_kwargs, second_no_src_origin = await _run_ptc_with_real_origin_classification(
        request=second_hitl_request,
        prior=carry.PriorAttempt(latest=first_no_src_interrupted, retried=None),
        from_server=False,
    )
    assert second_no_src_origin == "turn"
    assert second_no_src_kwargs["is_automation_turn"] is True

    # 仅带既有 automation_source_execution_id（无 automation_tool_mount）的中断续跑行同样识别
    legacy_first_resume_interrupted = {
        "conversation_response_id": "run-resume-legacy",
        "status": "interrupted",
        "turn_index": 1,
        "metadata": {
            "run_origin": "turn",
            "automation_source_execution_id": "exec-1",
        },
    }
    legacy_second_kwargs, legacy_second_origin = await _run_ptc_with_real_origin_classification(
        request=second_hitl_request,
        prior=carry.PriorAttempt(latest=legacy_first_resume_interrupted, retried=None),
        from_server=False,
    )
    assert legacy_second_origin == "turn"
    assert legacy_second_kwargs["is_automation_turn"] is True


@pytest.mark.asyncio
async def test_ptc_run_real_classification_command_report_back_for_open_automation() -> None:
    """命令回传: real carried_firing + real classify_origin -> 'automation', explicit is_automation_turn=True."""
    request = ChatRequest(
        workspace_id="ws-1",
        messages=[ChatMessage(role="user", content="command done")],
        query_type="system",
        report_source=CommandReport(
            kind="command_report",
            command_id="cmd-1",
            tool="Bash",
            status="completed",
        ),
        timezone="UTC",
        locale="en-US",
    )
    graph_kwargs, origin = await _run_ptc_with_real_origin_classification(
        request=request,
        prior=carry.PriorAttempt(
            latest={"status": "completed", "metadata": {"run_origin": "automation"}},
            retried=None,
            report_source_firing={
                "automation_execution_id": "exec-open-1",
                "automation_id": "auto-open-1",
            },
        ),
        from_server=True,
    )
    assert origin == "automation"
    assert "is_automation_turn" in graph_kwargs
    assert graph_kwargs["is_automation_turn"] is True


@pytest.mark.asyncio
async def test_ptc_run_real_classification_normal_chat_and_pinned_thread_followup() -> None:
    """普通对话（含自动化固定线程上的人工追问）: real classify_origin -> 'turn', explicit is_automation_turn=False."""
    request = ChatRequest(
        workspace_id="ws-1",
        messages=[ChatMessage(role="user", content="explain this section")],
        timezone="UTC",
        locale="en-US",
    )
    prior_completed_automation = {
        "conversation_response_id": "run-prev-auto",
        "status": "completed",
        "turn_index": 0,
        "metadata": {
            "run_origin": "automation",
            "automation_id": "auto-1",
            "automation_execution_id": "exec-1",
        },
    }
    graph_kwargs, origin = await _run_ptc_with_real_origin_classification(
        request=request,
        prior=carry.PriorAttempt(latest=prior_completed_automation, retried=None),
        from_server=False,
    )
    assert origin == "turn"
    assert "is_automation_turn" in graph_kwargs
    assert graph_kwargs["is_automation_turn"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("latest_attempt", "expected_mount"),
    [
        ({"status": "completed", "metadata": {"run_origin": "automation"}}, True),
        ({"status": "completed", "metadata": {"retried_origin": "automation"}}, True),
        ({"status": "completed", "metadata": {"run_origin": "turn"}}, False),
        (None, False),
    ],
)
async def test_thread_maintenance_aligns_is_automation_turn_with_latest_attempt(
    monkeypatch: pytest.MonkeyPatch,
    latest_attempt: dict[str, Any] | None,
    expected_mount: bool,
) -> None:
    """thread_maintenance._thread_agent matches latest run's automation mount flag for cache prefix parity."""
    captured_graph_kwargs: dict[str, object] = {}

    class _StopAfterMaintenanceGraph(Exception):
        pass

    async def _capture_graph_build(*args, **kwargs):
        captured_graph_kwargs.update(kwargs)
        raise _StopAfterMaintenanceGraph()

    session_mock = create_autospec(Session, instance=True)
    session_mock.sandbox = None
    ws_manager_instance = create_autospec(WorkspaceManager, instance=True)
    ws_manager_instance.get_session_for_workspace.return_value = session_mock
    ws_manager_cls = create_autospec(WorkspaceManager)
    ws_manager_cls.get_instance.return_value = ws_manager_instance

    inputs_mock = create_autospec(AgentInputs, instance=True)
    inputs_mock.project = SimpleNamespace(workspace_root="/tmp/ws")
    inputs_mock.thread_history = None
    inputs_mock.transcript_borrowed = ()
    inputs_mock.build_kwargs.return_value = {}

    fake_config = create_autospec(AgentConfig, instance=True)

    monkeypatch.setattr(
        conv_db,
        "get_thread_with_summary",
        create_autospec(
            conv_db.get_thread_with_summary,
            return_value={"workspace_id": "ws-1", "workspace_owner_id": "user-1"},
        ),
    )
    monkeypatch.setattr(
        thread_maintenance,
        "home_runs_in",
        create_autospec(thread_maintenance.home_runs_in, return_value="ws-1"),
    )
    monkeypatch.setattr(
        threads_read,
        "get_thread_metadata",
        create_autospec(threads_read.get_thread_metadata, return_value={}),
    )
    monkeypatch.setattr(
        tl_db,
        "get_latest_attempt",
        create_autospec(tl_db.get_latest_attempt, return_value=latest_attempt),
    )
    monkeypatch.setattr(
        WorkspaceManager,
        "get_instance",
        create_autospec(WorkspaceManager.get_instance, return_value=ws_manager_instance),
    )
    monkeypatch.setattr(
        TurnIdentity,
        "of",
        create_autospec(
            TurnIdentity.of,
            return_value=TurnIdentity("user-1", "user-1", "user-1"),
        ),
    )
    monkeypatch.setattr(
        TurnIdentity,
        "profile",
        create_autospec(TurnIdentity.profile, return_value=None),
    )
    monkeypatch.setattr(
        AgentInputs,
        "read",
        create_autospec(AgentInputs.read, return_value=inputs_mock),
    )
    monkeypatch.setattr(
        agent_build_mod,
        "build_agent_graph_with_session",
        create_autospec(
            agent_build_mod.build_agent_graph_with_session,
            side_effect=_capture_graph_build,
        ),
    )

    async with AsyncExitStack() as held:
        with pytest.raises(_StopAfterMaintenanceGraph):
            await thread_maintenance._thread_agent(
                "thread-1",
                "compact",
                config=fake_config,
                checkpointer=object(),
                user_id="user-1",
                held=held,
                route=TurnRoute("ws-1", "analyst", "user-1"),
            )

    assert "is_automation_turn" in captured_graph_kwargs
    assert captured_graph_kwargs["is_automation_turn"] is expected_mount


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("latest_attempt", "expected_mount"),
    [
        ({"status": "completed", "metadata": {"run_origin": "automation"}}, True),
        ({"status": "completed", "metadata": {"run_origin": "turn"}}, False),
    ],
)
async def test_handoff_brief_aligns_is_automation_turn_with_latest_attempt(
    monkeypatch: pytest.MonkeyPatch,
    latest_attempt: dict[str, Any] | None,
    expected_mount: bool,
) -> None:
    """handoff_brief.brief_for_turn matches latest run's automation mount flag for cache prefix parity."""
    captured_graph_kwargs: dict[str, object] = {}

    async def _capture_graph_build(*args, **kwargs):
        captured_graph_kwargs.update(kwargs)
        return SimpleNamespace(agent="ok")

    async def _fake_writers(_thread_id, _resolve, _reader):
        yield handoff_brief._Writer(
            model="gpt-test",
            config=create_autospec(AgentConfig, instance=True),
            ask=object(),  # type: ignore[arg-type]
            from_model="gpt-test",
        )

    session_mock = create_autospec(Session, instance=True)
    inputs_mock = create_autospec(AgentInputs, instance=True)
    inputs_mock.thread_id = "thread-1"
    inputs_mock.workspace_id = "ws-1"
    inputs_mock.project = SimpleNamespace(workspace_root="/tmp/ws")
    inputs_mock.identity = TurnIdentity("user-1", "user-1", "user-1")
    inputs_mock.build_kwargs.return_value = {}

    monkeypatch.setattr(
        conv_db,
        "get_thread_auth_meta",
        create_autospec(conv_db.get_thread_auth_meta, return_value={}),
    )
    async def _resolver_stub(*_args: Any, **_kwargs: Any) -> object:
        return object()

    monkeypatch.setattr(
        thread_maintenance,
        "_resolver",
        create_autospec(_resolver_stub, side_effect=_resolver_stub),
    )
    monkeypatch.setattr(
        tl_db,
        "get_latest_attempt",
        create_autospec(tl_db.get_latest_attempt, return_value=latest_attempt),
    )
    monkeypatch.setattr(
        handoff_brief,
        "_writers",
        create_autospec(handoff_brief._writers, side_effect=_fake_writers),
    )
    monkeypatch.setattr(
        handoff_brief,
        "_write",
        create_autospec(handoff_brief._write, return_value={"text": "brief"}),
    )
    monkeypatch.setattr(
        handoff_brief,
        "get_checkpointer",
        create_autospec(handoff_brief.get_checkpointer, return_value=object()),
    )
    monkeypatch.setattr(
        agent_build_mod,
        "build_agent_graph_with_session",
        create_autospec(
            agent_build_mod.build_agent_graph_with_session,
            side_effect=_capture_graph_build,
        ),
    )

    result = await handoff_brief.brief_for_turn(
        {"messages": []},
        session_mock,
        inputs_mock,
        user_id="user-1",
        route=TurnRoute("ws-1", "analyst", "user-1"),
        reader="claude-code-test",
    )
    assert result == {"text": "brief"}
    assert "is_automation_turn" in captured_graph_kwargs
    assert captured_graph_kwargs["is_automation_turn"] is expected_mount
