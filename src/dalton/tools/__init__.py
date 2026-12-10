"""Unified declarative Dalton tool registry and builder (`build_dalton_tools`) for main agents (PK.4, PK.11, PK.15, PK.19)."""

from __future__ import annotations

import importlib
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from langchain_core.tools import BaseTool

from src.dalton.capabilities import (
    CORE_CAPABILITY,
    CapabilityId,
    CapabilityRequirement,
    effective_capabilities,
    is_capability_requirement_satisfied,
    is_langsmith_tracing_active,
)
from src.dalton.settings import get_dalton_settings
from src.dalton.tools.coverage_tools import build_coverage_tools
from src.dalton.tools.director_tools import build_director_tools
from src.dalton.tools.watchlist_tools import build_watchlist_tools

logger = logging.getLogger(__name__)

_PERSONAL_WATCHLIST_TOOL_IDS: frozenset[str] = frozenset(
    {"coverage_tools_cos", "watchlist_tools", "watchlist_settings_tools"}
)

ToolRole = Literal["analyst", "chief_of_staff"]
ToolMinTier = Literal["any", "non_external", "internal"]
ToolKwargMode = Literal[
    "none",
    "filesystem",
    "allow_home",
    "fs_and_allow_home",
    "role_and_fs",
    "role",
    "fs_and_cos_role",
]

_ALL_ROLES: frozenset[str] = frozenset({"analyst", "chief_of_staff"})
_COS_ONLY: frozenset[str] = frozenset({"chief_of_staff"})
_ANALYST_ONLY: frozenset[str] = frozenset({"analyst"})


@dataclass(frozen=True)
class DaltonToolRegistration:
    """Declarative registration entry for one Dalton tool factory."""

    id: str
    module: str
    builder_name: str
    tool_names: tuple[str, ...]
    roles: frozenset[str]
    min_tier: ToolMinTier
    capability: CapabilityRequirement
    description: str
    any_capabilities: tuple[CapabilityId, ...] = ()
    kwarg_mode: ToolKwargMode = "none"
    single_tool: bool = False
    setting_gate: str | None = None
    swallow_errors: bool = True
    automation_only: bool = False


# Canonical ordered registry of every Dalton tool factory under `src/dalton/tools/`.
# Order matches the existing Everflow mounting order so Everflow tool lists stay
# byte-identical. Every tool exported from `src/dalton/tools/*.py` must be listed
# here with either `CORE_CAPABILITY` (None) or a specific `CapabilityId`.
DALTON_TOOL_REGISTRY: tuple[DaltonToolRegistration, ...] = (
    # --- Internal/admin tools mounted for both roles ---
    DaltonToolRegistration(
        id="notify_tools",
        module="src.dalton.tools.notify_tools",
        builder_name="create_notify_tools",
        tool_names=("dalton_notify_settings",),
        roles=_ALL_ROLES,
        min_tier="non_external",
        capability=CapabilityId.CHANNEL_GATEWAY,
        description="飞书/Discord 个人与群推送通知设置",
    ),
    DaltonToolRegistration(
        id="automation_report_tools",
        module="src.dalton.tools.automation_report_tools",
        builder_name="create_automation_report_tools",
        tool_names=("automation_report",),
        roles=_ALL_ROLES,
        min_tier="non_external",
        capability=CapabilityId.FUND_AUTOMATIONS,
        description="内部定时简报卡片/文本提交与状态查询",
        automation_only=True,
    ),
    DaltonToolRegistration(
        id="report_delivery_tools",
        module="src.dalton.tools.report_delivery_tools",
        builder_name="create_report_delivery_tools",
        tool_names=("dalton_report_delivery",),
        roles=_ALL_ROLES,
        min_tier="non_external",
        capability=CapabilityId.FUND_AUTOMATIONS,
        description="内部定时简报发送对象（report_profile）自助配置",
    ),
    DaltonToolRegistration(
        id="card_push_tools",
        module="src.dalton.tools.card_push_tools",
        builder_name="create_card_push_tools",
        tool_names=("dalton_card_push",),
        roles=_ALL_ROLES,
        min_tier="non_external",
        capability=CapabilityId.CHANNEL_GATEWAY,
        description="对话里把卡片推送到群或本人私信（每次弹确认卡；没有已启用的卡片发送器时不出现）",
    ),
    DaltonToolRegistration(
        id="market_digest_tools",
        module="src.dalton.tools.market_digest_tools",
        builder_name="create_market_digest_tools",
        tool_names=("market_digest_inputs",),
        roles=_ALL_ROLES,
        min_tier="non_external",
        capability=CapabilityId.FUND_AUTOMATIONS,
        description="内部市场摘要批次输入读取",
        automation_only=True,
    ),
    DaltonToolRegistration(
        id="market_digest_output_tools",
        module="src.dalton.tools.market_digest_output_tools",
        builder_name="create_market_digest_output_tools",
        tool_names=("market_digest_output",),
        roles=_ALL_ROLES,
        min_tier="non_external",
        capability=CapabilityId.FUND_AUTOMATIONS,
        description="内部市场摘要输出提交",
        automation_only=True,
    ),
    DaltonToolRegistration(
        id="ai_finance_inputs_tools",
        module="src.dalton.tools.ai_finance_inputs_tools",
        builder_name="create_ai_finance_inputs_tools",
        tool_names=("ai_finance_prepare", "ai_finance_read"),
        roles=_ALL_ROLES,
        min_tier="non_external",
        capability=CapabilityId.FUND_AUTOMATIONS,
        description="内部 AI Finance 日报数据准备与读取",
        automation_only=True,
    ),
    DaltonToolRegistration(
        id="ai_finance_signals_tools",
        module="src.dalton.tools.ai_finance_signals_tools",
        builder_name="create_ai_finance_signals_tools",
        tool_names=("ai_finance_signals",),
        roles=_ALL_ROLES,
        min_tier="non_external",
        capability=CapabilityId.FUND_AUTOMATIONS,
        description="内部 AI Finance 信号管理",
        automation_only=True,
    ),
    DaltonToolRegistration(
        id="ai_finance_report_tools",
        module="src.dalton.tools.ai_finance_report_tools",
        builder_name="create_ai_finance_report_tools",
        tool_names=("ai_finance_report",),
        roles=_ALL_ROLES,
        min_tier="non_external",
        capability=CapabilityId.FUND_AUTOMATIONS,
        description="内部 AI Finance 日报提交",
        automation_only=True,
    ),
    DaltonToolRegistration(
        id="podcast_weekly_tools",
        module="src.dalton.tools.podcast_weekly_tools",
        builder_name="create_podcast_weekly_tools",
        tool_names=("podcast_weekly_read", "podcast_weekly_write"),
        roles=_ALL_ROLES,
        min_tier="non_external",
        capability=CapabilityId.FUND_AUTOMATIONS,
        description="内部播客周报读写",
        kwarg_mode="filesystem",
    ),
    # --- Shared Dalton tools mounted for both roles ---
    DaltonToolRegistration(
        id="feishu_tools",
        module="src.dalton.tools.feishu_tools",
        builder_name="create_feishu_tools",
        tool_names=(
            "feishu_read",
            "feishu_list_wiki",
            "feishu_create_doc",
            "feishu_append",
            "feishu_grant_access",
        ),
        roles=_ALL_ROLES,
        min_tier="any",
        capability=CapabilityId.FEISHU_DOCS,
        description="飞书文档与知识空间读写",
        kwarg_mode="filesystem",
        setting_gate="dalton_enabled",
    ),
    DaltonToolRegistration(
        id="issue_tools",
        module="src.dalton.tools.issue_tools",
        builder_name="create_issue_tools",
        tool_names=("report_issue",),
        roles=_ALL_ROLES,
        min_tier="any",
        capability=CapabilityId.PROBLEM_REPORTS,
        description="内部运行问题工单上报工具（report_issue）",
        setting_gate="dalton_enabled",
    ),
    DaltonToolRegistration(
        id="thread_model_tools",
        module="src.dalton.tools.thread_model_tools",
        builder_name="create_thread_model_tools",
        tool_names=("switch_thread_model",),
        roles=_ALL_ROLES,
        min_tier="any",
        capability=CORE_CAPABILITY,
        description="核心：当前线程模型切换",
    ),
    DaltonToolRegistration(
        id="monitor_tools",
        module="src.dalton.tools.monitor_tools",
        builder_name="create_monitor_tools",
        tool_names=("dalton_monitor",),
        roles=_ALL_ROLES,
        min_tier="any",
        capability=CORE_CAPABILITY,
        description="核心：工作区交互式监控面板发布与更新",
        kwarg_mode="allow_home",
        setting_gate="artifact_publishing",
    ),
    DaltonToolRegistration(
        id="calendar_tools",
        module="src.dalton.tools.calendar_tools",
        builder_name="create_calendar_tools",
        tool_names=("dalton_calendar",),
        roles=_ALL_ROLES,
        min_tier="any",
        capability=CORE_CAPABILITY,
        any_capabilities=(
            CapabilityId.GOOGLE_CALENDAR,
            CapabilityId.FEISHU_CALENDAR,
        ),
        description="个人日历：查看 Google 日历与飞书日历；Google 日历可在本人确认后新建、修改或删除日程（按已启用能力门控）",
        setting_gate="dalton_enabled",
    ),
    DaltonToolRegistration(
        id="watchlist_tools",
        module="src.dalton.tools.watchlist_tools",
        builder_name="build_watchlist_tools",
        tool_names=(
            "watchlist_query_metrics",
            "watchlist_create_custom_column",
            "watchlist_apply_table_state",
        ),
        roles=_ALL_ROLES,
        min_tier="any",
        capability=CORE_CAPABILITY,
        description="核心：本人私有会话关注列表指标查询、自定义指标列创建与表格状态指令",
        setting_gate="dalton_enabled",
        swallow_errors=False,
    ),
    # --- Chief of Staff role tools ---
    DaltonToolRegistration(
        id="knowledge_tools_cos",
        module="src.dalton.tools.knowledge_tools",
        builder_name="create_knowledge_tools",
        tool_names=("knowledge_update", "knowledge_append_verdict", "knowledge_read"),
        roles=_COS_ONLY,
        min_tier="any",
        capability=CORE_CAPABILITY,
        description="核心：公司与行业投研知识层读写",
        kwarg_mode="role_and_fs",
        setting_gate="knowledge",
    ),
    DaltonToolRegistration(
        id="director_tools_cos",
        module="src.dalton.tools.director_tools",
        builder_name="build_director_tools",
        tool_names=(
            "dalton_coverage_board",
            "dalton_record_plan",
            "dalton_cross_unit_request",
            "dalton_coverage_unit",
            "dalton_agenda_note",
            "dalton_watch_event",
            "dalton_resolve_signals",
            "dalton_publish_earnings_calendar",
            "dalton_schedule_automation",
            "dalton_coverage_tracking",
            "dalton_system_jobs",
        ),
        roles=_COS_ONLY,
        min_tier="any",
        capability=CORE_CAPABILITY,
        description="核心：研究总监看板、覆盖单元、追踪与系统任务工具",
        kwarg_mode="role_and_fs",
        setting_gate="autonomy",
        swallow_errors=False,
    ),
    DaltonToolRegistration(
        id="coverage_tools_cos",
        module="src.dalton.tools.coverage_tools",
        builder_name="build_coverage_tools",
        tool_names=("dalton_coverage",),
        roles=_COS_ONLY,
        min_tier="any",
        capability=CORE_CAPABILITY,
        description="核心：用户覆盖标的名单管理",
        kwarg_mode="role",
        setting_gate="autonomy",
        swallow_errors=False,
    ),
    DaltonToolRegistration(
        id="mandate_tools_cos",
        module="src.dalton.tools.mandate_tools",
        builder_name="build_mandate_tools",
        tool_names=("dalton_mandate",),
        roles=_COS_ONLY,
        min_tier="any",
        capability=CORE_CAPABILITY,
        description="核心：赔率门槛查看与确认卡修改（管理员改团队一套，外部成员改自己的一套）",
        kwarg_mode="role",
        swallow_errors=False,
    ),
    DaltonToolRegistration(
        id="company_task_tools_cos",
        module="src.dalton.tools.company_task_tools",
        builder_name="create_company_task_tools",
        tool_names=("dalton_company_tasks",),
        roles=_COS_ONLY,
        min_tier="non_external",
        capability=CORE_CAPABILITY,
        description="核心：公司公共 Agent 定时任务查看与管理员确认后管理",
        setting_gate="autonomy",
    ),
    DaltonToolRegistration(
        id="conversation_tools_cos",
        module="src.dalton.tools.conversation_tools",
        builder_name="create_conversation_tools",
        tool_names=("conversation_search",),
        roles=_COS_ONLY,
        min_tier="internal",
        capability=CapabilityId.CONVERSATION_ARCHIVE,
        description="历史团队对话归档检索",
        kwarg_mode="role",
    ),
    DaltonToolRegistration(
        id="language_tools_cos",
        module="src.dalton.tools.publish_tools",
        builder_name="create_language_tools",
        tool_names=("check_language",),
        roles=_COS_ONLY,
        min_tier="any",
        capability=CORE_CAPABILITY,
        description="核心：研究文稿语言审校",
        kwarg_mode="filesystem",
        setting_gate="publish",
    ),
    DaltonToolRegistration(
        id="check_done_tools_cos",
        module="src.dalton.tools.check_done_tools",
        builder_name="create_check_done_tools",
        tool_names=("dalton_check_done",),
        roles=_COS_ONLY,
        min_tier="any",
        capability=CORE_CAPABILITY,
        description="核心：研究总监工作流闭环检查",
        kwarg_mode="fs_and_cos_role",
        setting_gate="knowledge_or_autonomy",
    ),
    DaltonToolRegistration(
        id="watchlist_settings_tools",
        module="src.dalton.tools.watchlist_tools",
        builder_name="build_watchlist_settings_tools",
        tool_names=("watchlist_manage_columns",),
        roles=_COS_ONLY,
        min_tier="any",
        capability=CORE_CAPABILITY,
        description="核心：本人关注列表自定义列的查看、修改与删除，以及表头预设的查看、新建、修改与删除",
        setting_gate="dalton_enabled",
    ),
    DaltonToolRegistration(
        id="workspace_switch_tools",
        module="src.dalton.tools.workspace_switch_tools",
        builder_name="create_workspace_switch_tools",
        tool_names=("dalton_workspace_settings",),
        roles=_COS_ONLY,
        min_tier="any",
        capability=CORE_CAPABILITY,
        any_capabilities=(
            CapabilityId.COMPANY_WIKI,
            CapabilityId.SALES_NOTES,
            CapabilityId.CONVERSATION_ARCHIVE,
        ),
        description="工作区自动入库与团队记忆开关：查看与修改（修改需经用户确认）",
        setting_gate="dalton_enabled",
    ),
    # --- Analyst role tools ---
    DaltonToolRegistration(
        id="colleague_workspace_analyst",
        module="src.dalton.tools.colleague_workspace_tools",
        builder_name="create_colleague_workspace_tools",
        tool_names=("colleague_workspace",),
        roles=_ANALYST_ONLY,
        min_tier="any",
        capability=CapabilityId.COLLEAGUE_SHARING,
        description="工作区分析师跨工作区读取与向当前工作区服务端复制",
    ),
    DaltonToolRegistration(
        id="knowledge_tools_analyst",
        module="src.dalton.tools.knowledge_tools",
        builder_name="create_knowledge_tools",
        tool_names=("knowledge_update", "knowledge_append_verdict", "knowledge_read"),
        roles=_ANALYST_ONLY,
        min_tier="any",
        capability=CORE_CAPABILITY,
        description="核心：公司与行业投研知识层读写",
        kwarg_mode="role_and_fs",
        setting_gate="knowledge",
    ),
    DaltonToolRegistration(
        id="check_done_tools_analyst",
        module="src.dalton.tools.check_done_tools",
        builder_name="create_check_done_tools",
        tool_names=("dalton_check_done",),
        roles=_ANALYST_ONLY,
        min_tier="any",
        capability=CORE_CAPABILITY,
        description="核心：分析师工作流闭环检查",
        kwarg_mode="filesystem",
        setting_gate="knowledge",
    ),
    DaltonToolRegistration(
        id="publish_tools_analyst",
        module="src.dalton.tools.publish_tools",
        builder_name="create_publish_tools",
        tool_names=("check_draft", "check_language", "publish_report"),
        roles=_ANALYST_ONLY,
        min_tier="any",
        capability=CORE_CAPABILITY,
        description="核心：研报数字核验、语言审校与正式发布",
        kwarg_mode="filesystem",
        setting_gate="publish",
    ),
    DaltonToolRegistration(
        id="model_audit_tools_analyst",
        module="src.dalton.tools.model_audit_tools",
        builder_name="create_model_audit_tools",
        tool_names=("check_model_numbers",),
        roles=_ANALYST_ONLY,
        min_tier="any",
        capability=CORE_CAPABILITY,
        description="核心：财务模型历史实际值与累计拆单季服务端数字核验",
        kwarg_mode="filesystem",
        setting_gate="dalton_enabled",
    ),
    DaltonToolRegistration(
        id="director_tools_analyst",
        module="src.dalton.tools.director_tools",
        builder_name="build_director_tools",
        tool_names=(
            "dalton_schedule_automation",
            "dalton_coverage_tracking",
            "dalton_system_jobs",
        ),
        roles=_ANALYST_ONLY,
        min_tier="any",
        capability=CORE_CAPABILITY,
        description="核心：分析师自动化调度、覆盖追踪与系统任务工具",
        kwarg_mode="role_and_fs",
        setting_gate="autonomy",
        swallow_errors=False,
    ),
    DaltonToolRegistration(
        id="conversation_tools_analyst",
        module="src.dalton.tools.conversation_tools",
        builder_name="create_conversation_tools",
        tool_names=("conversation_search",),
        roles=_ANALYST_ONLY,
        min_tier="internal",
        capability=CapabilityId.CONVERSATION_ARCHIVE,
        description="历史团队对话归档检索",
        kwarg_mode="role",
    ),
    # --- Bridge-backed ingest & transcription tools (both roles) ---
    DaltonToolRegistration(
        id="wiki_tools",
        module="src.dalton.tools.wiki_tools",
        builder_name="build_ingest_company_wiki_tool",
        tool_names=("ingest_company_wiki",),
        roles=_ALL_ROLES,
        min_tier="any",
        capability=CapabilityId.COMPANY_WIKI,
        description="内部公司资料库（Wiki）入库",
        kwarg_mode="fs_and_allow_home",
        single_tool=True,
    ),
    DaltonToolRegistration(
        id="ingest_sales_note_tool",
        module="src.dalton.tools.ingest_tools",
        builder_name="build_ingest_sales_note_tool",
        tool_names=("ingest_sales_note",),
        roles=_ALL_ROLES,
        min_tier="any",
        capability=CapabilityId.SALES_NOTES,
        description="销售笔记入库",
        kwarg_mode="fs_and_allow_home",
        single_tool=True,
    ),
    DaltonToolRegistration(
        id="ingest_research_tool",
        module="src.dalton.tools.ingest_tools",
        builder_name="build_ingest_research_tool",
        tool_names=("ingest_research",),
        roles=_ALL_ROLES,
        min_tier="any",
        capability=(CapabilityId.COMPANY_WIKI, CapabilityId.SALES_NOTES),
        description="研究资料统一入库路由（Wiki / 销售笔记）",
        kwarg_mode="fs_and_allow_home",
        single_tool=True,
    ),
    DaltonToolRegistration(
        id="transcription_tools",
        module="src.dalton.tools.transcription_tools",
        builder_name="build_prepare_transcription_tool",
        tool_names=("prepare_transcription",),
        roles=_ALL_ROLES,
        min_tier="any",
        capability=CapabilityId.TRANSCRIPTION,
        description="录音音频转写任务准备",
        kwarg_mode="fs_and_allow_home",
        single_tool=True,
        setting_gate="transcription",
    ),
    DaltonToolRegistration(
        id="mail_tools",
        module="src.dalton.tools.mail_tools",
        builder_name="create_mail_tools",
        tool_names=("dalton_mail",),
        roles=_ALL_ROLES,
        min_tier="non_external",
        capability=CORE_CAPABILITY,
        any_capabilities=(
            CapabilityId.FEISHU_MAIL,
            CapabilityId.GOOGLE_GMAIL,
        ),
        description="个人邮箱只读查询（飞书邮箱与 Gmail，按已启用能力门控）",
        setting_gate="dalton_enabled",
    ),
)


def _passes_setting_gate(
    gate: str | None,
    *,
    settings: Any,
    artifact_publishing_on: bool,
    transcription_on: bool,
) -> bool:
    if gate is None:
        return True
    if gate == "dalton_enabled":
        return bool(settings.enabled)
    if gate == "artifact_publishing":
        return bool(settings.enabled and artifact_publishing_on)
    if gate == "knowledge":
        return bool(settings.knowledge.enabled)
    if gate == "autonomy":
        return bool(settings.autonomy.enabled)
    if gate == "conversations":
        return bool(settings.conversations.enabled)
    if gate == "publish":
        return bool(settings.publish.enabled)
    if gate == "knowledge_or_autonomy":
        return bool(settings.knowledge.enabled or settings.autonomy.enabled)
    if gate == "transcription":
        return bool(transcription_on)
    raise ValueError(f"Unknown Dalton tool setting_gate: {gate!r}")


def _passes_tier_gate(
    min_tier: ToolMinTier,
    *,
    tier_mounts_internal_tools: bool,
    tier_mounts_conversation_search: bool,
) -> bool:
    if min_tier == "any":
        return True
    if min_tier == "non_external":
        return tier_mounts_internal_tools
    if min_tier == "internal":
        return tier_mounts_conversation_search
    raise ValueError(f"Unknown Dalton tool min_tier: {min_tier!r}")


def _resolve_builder(entry: DaltonToolRegistration) -> Any:
    if entry.builder_name == "build_director_tools" and entry.module == "src.dalton.tools.director_tools":
        return build_director_tools
    if entry.builder_name == "build_coverage_tools" and entry.module == "src.dalton.tools.coverage_tools":
        return build_coverage_tools
    if entry.builder_name == "build_watchlist_tools" and entry.module == "src.dalton.tools.watchlist_tools":
        return build_watchlist_tools
    mod = importlib.import_module(entry.module)
    return getattr(mod, entry.builder_name)


def _invoke_tool_builder(
    entry: DaltonToolRegistration,
    *,
    role: str,
    filesystem_backend: Any,
) -> list[BaseTool]:
    builder = _resolve_builder(entry)
    allow_home = role == "chief_of_staff"

    if entry.kwarg_mode == "none":
        built = builder()
    elif entry.kwarg_mode == "filesystem":
        built = builder(filesystem_backend=filesystem_backend)
    elif entry.kwarg_mode == "allow_home":
        built = builder(allow_home_workspace=allow_home)
    elif entry.kwarg_mode == "fs_and_allow_home":
        built = builder(
            filesystem_backend=filesystem_backend,
            allow_home_workspace=allow_home,
        )
    elif entry.kwarg_mode == "role_and_fs":
        built = builder(role=role, filesystem_backend=filesystem_backend)
    elif entry.kwarg_mode == "role":
        built = builder(role=role)
    elif entry.kwarg_mode == "fs_and_cos_role":
        built = builder(filesystem_backend=filesystem_backend, role="chief_of_staff")
    else:
        raise ValueError(f"Unknown kwarg_mode: {entry.kwarg_mode!r}")

    if entry.single_tool:
        return [built]
    return list(built)


def build_dalton_tools(
    role: str,
    filesystem_backend: Any = None,
    *,
    enabled: bool | None = None,
    user_tier: str | None = None,
    team_memory_enabled: bool = False,
    allow_personal_watchlist: bool = True,
    is_automation_turn: bool = False,
) -> list[BaseTool]:
    """Return role- and capability-appropriate Dalton tools for the main agent (`DALTON-HOOK(dalton-tools)`).

    Tools are declared in :data:`DALTON_TOOL_REGISTRY` with their factory,
    allowed roles, minimum caller tier, and required :class:`CapabilityId`
    (or ``None`` for core-universal tools). Tools whose capability is disabled
    in the active deployment are never mounted.

    ``team_memory_enabled`` is kept for signature compatibility; top-level tool
    mounting follows deployment/tier availability only so switching the user
    toggle never changes the top-level tool list.
    """
    _ = team_memory_enabled
    from src.dalton.access_tiers import is_internal_tier
    from src.dalton.services.transcriptions import is_transcription_enabled
    from src.dalton.settings import is_artifact_publishing_enabled

    settings = get_dalton_settings()
    is_enabled = enabled if enabled is not None else (
        settings.enabled
        or settings.knowledge.enabled
        or settings.publish.enabled
        or settings.autonomy.enabled
        or settings.conversations.enabled
    )
    if not is_enabled:
        return []

    active_role = "chief_of_staff" if role == "chief_of_staff" else "analyst"
    active_caps = effective_capabilities(
        dalton_enabled=True,
        conversations_enabled=bool(settings.conversations.enabled),
        data_jobs_enabled=bool(settings.data_jobs.enabled),
    )

    # DALTON-HOOK(team-memory-toggle): mount conversation_search from deployment/tier availability only (not personal toggle)
    tier_mounts_internal_tools = user_tier is None or user_tier != "external"
    tier_mounts_conversation_search = user_tier is None or is_internal_tier(user_tier)
    artifact_publishing_on = is_artifact_publishing_enabled()
    transcription_on = is_transcription_enabled()

    tools: list[BaseTool] = []
    for entry in DALTON_TOOL_REGISTRY:
        if entry.automation_only and not is_automation_turn:
            continue
        if active_role not in entry.roles:
            continue
        if entry.id in _PERSONAL_WATCHLIST_TOOL_IDS and not allow_personal_watchlist:
            continue
        if entry.id in ("calendar_tools", "mail_tools") and is_langsmith_tracing_active():
            continue
        if not _passes_tier_gate(
            entry.min_tier,
            tier_mounts_internal_tools=tier_mounts_internal_tools,
            tier_mounts_conversation_search=tier_mounts_conversation_search,
        ):
            continue
        if not is_capability_requirement_satisfied(entry.capability, active_caps):
            continue
        if entry.any_capabilities and not any(
            cap in active_caps for cap in entry.any_capabilities
        ):
            continue
        if not _passes_setting_gate(
            entry.setting_gate,
            settings=settings,
            artifact_publishing_on=artifact_publishing_on,
            transcription_on=transcription_on,
        ):
            continue
        if entry.swallow_errors:
            try:
                tools.extend(
                    _invoke_tool_builder(
                        entry,
                        role=role,
                        filesystem_backend=filesystem_backend,
                    )
                )
            except Exception as e:
                logger.debug("[DALTON_TOOLS] %s not loaded: %s", entry.id, e)
        else:
            tools.extend(
                _invoke_tool_builder(
                    entry,
                    role=role,
                    filesystem_backend=filesystem_backend,
                )
            )

    return tools


def _attempt_is_automation(attempt: Mapping[str, Any] | None) -> bool:
    """Return True when a persisted run row originated from an automation run."""
    if not isinstance(attempt, Mapping):
        return False
    meta = attempt.get("metadata")
    if not isinstance(meta, Mapping):
        return False
    run_origin = meta.get("run_origin")
    if run_origin == "automation":
        return True
    if meta.get("retried_origin") == "automation":
        return True
    if meta.get("automation_tool_mount") is True:
        return True
    if meta.get("automation_id") or meta.get("automation_execution_id"):
        return True
    # A retry or approval resume that continues an automation's report run.
    if meta.get("automation_report_continues"):
        return True
    if meta.get("automation_source_execution_id") and run_origin in (None, "turn"):
        return True
    raw_origin = meta.get("origin")
    if isinstance(raw_origin, Mapping) and raw_origin.get("type") == "automation":
        return True
    if raw_origin == "automation":
        return True
    return False


def is_automation_tool_mount_turn(
    *,
    run_origin: str | None = None,
    retried_origin: str | None = None,
    hitl_resume: bool = False,
    latest_attempt: Mapping[str, Any] | None = None,
    between_turns: bool = False,
) -> bool:
    """Decide whether automation-only Dalton tools should be mounted for a graph build.

    Covers:
    - Live turns (`between_turns=False`): direct automation runs, report-back
      continuations and restart resumes (`run_origin == "automation"`), manual
      retries of automation turns (`retried_origin == "automation"`), and HITL
      resumes of interrupted automation turns (`hitl_resume=True` with an
      interrupted automation `latest_attempt`).
    - Between-turn maintenance builds (`between_turns=True`, e.g. compaction and
      handoff briefs): matches the thread's latest run so the tool list and
      provider prompt-cache prefix stay aligned with the next turn.
    """
    if run_origin == "automation" or retried_origin == "automation":
        return True
    if hitl_resume:
        return (
            isinstance(latest_attempt, Mapping)
            and latest_attempt.get("status") == "interrupted"
            and _attempt_is_automation(latest_attempt)
        )
    if between_turns:
        return _attempt_is_automation(latest_attempt)
    return False


async def resolve_thread_automation_tool_mount(thread_id: str) -> bool:
    """Resolve automation-only tool mounting for between-turn builds on ``thread_id``."""
    from src.server.database.runs import lifecycle as tl_db

    try:
        latest = await tl_db.get_latest_attempt(thread_id)
    except Exception:
        logger.debug(
            "latest run read failed for automation tool mount on thread %s",
            thread_id,
            exc_info=True,
        )
        latest = None
    return is_automation_tool_mount_turn(
        latest_attempt=latest,
        between_turns=True,
    )


__all__ = [
    "DALTON_TOOL_REGISTRY",
    "DaltonToolRegistration",
    "build_coverage_tools",
    "build_dalton_tools",
    "build_director_tools",
    "build_watchlist_tools",
    "is_automation_tool_mount_turn",
    "resolve_thread_automation_tool_mount",
]
