"""Deployment-scoped capability registry and gating helpers (Standalone Core §3.1).

Single source of truth for which optional Everflow / host-coupled capabilities
are active in the current deployment:

- ``DeploymentProfile.EVERFLOW``: all capabilities default on, except
  ``transcription`` (requires ``DALTON_TRANSCRIPTION_ENABLED`` or
  ``DALTON_CAP_TRANSCRIPTION`` plus configured ``DALTON_ASR_STORAGE_*``) and
  ``upstream_research_skills`` (hidden by default in Everflow production;
  Dalton's own research skills replace ``langalpha-research`` and upstream
  ``onboarding``).
- ``DeploymentProfile.CORE``: optional proprietary capabilities default off;
  ``company_wiki`` and ``upstream_research_skills`` default on.

Evaluation is a pure function with **no mutable module-level cache**, so
multi-worker processes (``--workers N``) and unit tests that mutate env vars
always observe a consistent, deterministic view. Capabilities are static for
a deployment; changing them requires restarting backend processes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sys
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, TypeVar

from src.dalton.profile import DeploymentProfile, parse_env_bool, resolve_profile

logger = logging.getLogger(__name__)
_ServerT = TypeVar("_ServerT")

# Sentinel marking core-universal tools, routes, and background loops that do
# not require any optional capability.
CORE_CAPABILITY: None = None

_FALSY_VALUES = frozenset({"0", "false", "no", "off"})

HOST_PLATFORM_MACOS = "macos"
HOST_PLATFORM_LINUX = "linux"
HOST_PLATFORM_UNKNOWN = "unknown"
VALID_HOST_PLATFORMS: frozenset[str] = frozenset({HOST_PLATFORM_MACOS, HOST_PLATFORM_LINUX})


def resolve_host_platform(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve the deployment host platform (``macos`` | ``linux``) from ``DALTON_HOST_PLATFORM``.

    Container ``sys.platform`` has zero influence on the result:
    - Explicit ``DALTON_HOST_PLATFORM``: ``macos`` (or ``darwin``) -> ``"macos"``;
      ``linux`` -> ``"linux"``; any unrecognized non-empty value logs a warning
      and returns ``"unknown"`` (fail-closed for macOS-only capabilities).
    - When unset or blank: ``DeploymentProfile.EVERFLOW`` defaults to ``"macos"``
      and ``DeploymentProfile.CORE`` defaults to ``"linux"``.
    """
    env = os.environ if environ is None else environ
    raw = env.get("DALTON_HOST_PLATFORM")
    if raw is not None and raw.strip():
        cleaned = raw.strip().lower()
        if cleaned in (HOST_PLATFORM_MACOS, "darwin"):
            return HOST_PLATFORM_MACOS
        if cleaned == HOST_PLATFORM_LINUX:
            return HOST_PLATFORM_LINUX
        logger.warning(
            "Unrecognized DALTON_HOST_PLATFORM=%r; treating host platform as %r (fail-closed for macOS-only capabilities).",
            raw,
            HOST_PLATFORM_UNKNOWN,
        )
        return HOST_PLATFORM_UNKNOWN

    active_profile = (
        resolve_profile(
            app_env=env.get("APP_ENV", "") if environ is not None else None,
            dalton_profile=env.get("DALTON_PROFILE", "") if environ is not None else None,
        )
        if profile is None
        else profile
    )
    return HOST_PLATFORM_MACOS if active_profile is DeploymentProfile.EVERFLOW else HOST_PLATFORM_LINUX


class CapabilityId(StrEnum):
    """Optional Dalton capabilities gated at deployment time."""

    RESEARCHDATA_BRIDGE = "researchdata_bridge"  # 宿主机研究桥接总开关
    ALPHAENGINE = "alphaengine"  # 卖方研报与纪要（独立研究连接器，需 macOS 宿主）
    GUIDEPOINT = "guidepoint"  # 专家访谈库（独立研究连接器）
    COMPANY_WIKI = "company_wiki"  # 内部 Wiki 读写（开源研究宿主连接器）
    SALES_NOTES = "sales_notes"  # 销售笔记检索与入库（独立研究连接器）
    TMTB = "tmtb"  # TMT 总结库（独立研究连接器）
    FUNDA_AI = "funda_ai"  # FUNDA AI 研究库（独立研究连接器）
    BBG = "bbg"  # 彭博终端导出只读数据序列（独立研究连接器）
    ESTIMATES = "estimates"  # 卖方一致预期与隐含估值快照（独立研究连接器）
    CN_HK = "cn_hk"  # 港 A 股公告、问答与备用行情（独立研究连接器）
    COMMUNITY_SOURCES = "community_sources"  # 社区来源：雪球、员工评论、last30days、X 时间线
    FEISHU_DOCS = "feishu_docs"  # 飞书文档/知识空间读写（依赖 channel_gateway）
    TRANSCRIPTION = "transcription"  # 语音转写（独立转写服务 + 转写专用存储）
    CHANNEL_GATEWAY = "channel_gateway"  # 多渠道网关总开关
    CHANNEL_FEISHU = "channel_feishu"  # 飞书卡片与群绑定（依赖 channel_gateway）
    CHANNEL_DISCORD = "channel_discord"  # Discord 频道与私信（依赖 channel_gateway）
    CHANNEL_WEIXIN = "channel_weixin"  # 微信扫码与机器人绑定（依赖 channel_gateway）
    CONVERSATION_ARCHIVE = "conversation_archive"  # 历史团队对话归档检索
    DATA_JOBS = "data_jobs"  # 确定性定时数据采集任务与看板源
    FUND_AUTOMATIONS = "fund_automations"  # 内部定时简报模板、市场摘要与播客周报工具
    PROBLEM_REPORTS = "problem_reports"  # 内部运行问题工单上报工具（report_issue）
    NATIVE_OAUTH_SYNC = "native_oauth_sync"  # 私有订阅 OAuth 模型目录与同步面板
    COLLEAGUE_SHARING = "colleague_sharing"  # 同事工作区共享与智能体跨区访问
    GOOGLE_CALENDAR = "google_calendar"  # 个人 Google 日历 OAuth 连接与对话工具（查看日程，确认后新建、修改、删除）
    FEISHU_CALENDAR = "feishu_calendar"  # 个人飞书日历 OAuth 连接与对话工具（查看日程）
    FEISHU_MAIL = "feishu_mail"  # 个人飞书邮箱 OAuth 连接与对话工具
    GOOGLE_GMAIL = "google_gmail"  # 个人 Gmail OAuth 连接与对话工具
    UPSTREAM_RESEARCH_SKILLS = "upstream_research_skills"  # 上游 langalpha-research 技能包与上游 onboarding（Core 默认开，Everflow 默认关）
    MCP_GATEWAY = "mcp_gateway"  # 远程 MCP 网关（OAuth 2.1 授权层与 /mcp 端点，默认关闭）


@dataclass(frozen=True)
class CapabilitySpec:
    """Static metadata describing one optional capability."""

    id: CapabilityId
    description: str
    depends_on: tuple[CapabilityId, ...] = ()
    everflow_default: bool = True
    core_default: bool = False
    # "<module>:<attribute>" of the channel's card sender (src/dalton/channels/card_sender.py).
    card_sender: str | None = None

    @property
    def env_var(self) -> str:
        """Canonical explicit override env var (``DALTON_CAP_<NAME>``)."""
        return f"DALTON_CAP_{self.id.value.upper()}"


_RAW_CAPABILITY_SPECS: tuple[CapabilitySpec, ...] = (
    CapabilitySpec(
        id=CapabilityId.RESEARCHDATA_BRIDGE,
        description="宿主机研究桥接总开关",
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.ALPHAENGINE,
        description="卖方研报与纪要（独立研究连接器，需 macOS 宿主）",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.GUIDEPOINT,
        description="专家访谈库（独立研究连接器）",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.COMPANY_WIKI,
        description="内部 Wiki 读写（开源研究宿主连接器）",
        depends_on=(),
        everflow_default=True,
        core_default=True,
    ),
    CapabilitySpec(
        id=CapabilityId.SALES_NOTES,
        description="销售笔记检索与入库（独立研究连接器）",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.TMTB,
        description="TMT 总结库（独立研究连接器）",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.FUNDA_AI,
        description="FUNDA AI 研究库（独立研究连接器）",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.BBG,
        description="彭博终端导出只读数据序列（独立研究连接器）",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.ESTIMATES,
        description="卖方一致预期与隐含估值快照（独立研究连接器）",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.CN_HK,
        description="港 A 股公告、财务问答与备用行情（独立研究连接器）",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.COMMUNITY_SOURCES,
        description="社区来源：雪球、员工评论、last30days、X 时间线（独立研究连接器）",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.FEISHU_DOCS,
        description="飞书文档/知识空间读写（依赖 channel_gateway）",
        depends_on=(CapabilityId.CHANNEL_GATEWAY,),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.TRANSCRIPTION,
        description="语音转写（独立转写服务 + 转写专用存储）",
        depends_on=(),
        everflow_default=False,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.CHANNEL_GATEWAY,
        description="多渠道网关总开关",
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.CHANNEL_FEISHU,
        description="飞书卡片与群绑定（依赖 channel_gateway）",
        depends_on=(CapabilityId.CHANNEL_GATEWAY,),
        everflow_default=True,
        core_default=False,
        card_sender="src.dalton.channels.feishu:SENDER",
    ),
    CapabilitySpec(
        id=CapabilityId.CHANNEL_DISCORD,
        description="Discord 频道与私信（依赖 channel_gateway）",
        depends_on=(CapabilityId.CHANNEL_GATEWAY,),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.CHANNEL_WEIXIN,
        description="微信扫码与机器人绑定（依赖 channel_gateway）",
        depends_on=(CapabilityId.CHANNEL_GATEWAY,),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.CONVERSATION_ARCHIVE,
        description="历史团队对话归档检索",
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.DATA_JOBS,
        description="确定性定时数据采集任务与看板源",
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.FUND_AUTOMATIONS,
        description="内部定时简报模板、市场摘要与播客周报工具",
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.PROBLEM_REPORTS,
        description="内部运行问题工单上报工具（report_issue）",
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.NATIVE_OAUTH_SYNC,
        description="私有订阅 OAuth 模型目录与同步面板",
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.COLLEAGUE_SHARING,
        description="同事工作区共享与智能体跨区访问",
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.GOOGLE_CALENDAR,
        description="个人 Google 日历连接：查看日程，经本人确认后新建、修改或删除日程",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.FEISHU_CALENDAR,
        description="个人飞书日历连接：在私密对话中查看日程",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.FEISHU_MAIL,
        description="个人飞书邮箱连接与邮件检索收发",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.GOOGLE_GMAIL,
        description="个人 Gmail 连接与读信建草稿",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.UPSTREAM_RESEARCH_SKILLS,
        description="上游 langalpha-research 研究技能包与上游 onboarding（独立核心安装默认开启，Everflow 生产默认关闭）",
        depends_on=(),
        everflow_default=False,
        core_default=True,
    ),
    CapabilitySpec(
        id=CapabilityId.MCP_GATEWAY,
        description="远程 MCP 网关（OAuth 2.1 授权层、授权管理与 /mcp 端点，默认关闭）",
        depends_on=(),
        everflow_default=False,
        core_default=False,
    ),
)

CAPABILITY_SPECS: Mapping[CapabilityId, CapabilitySpec] = MappingProxyType(
    {spec.id: spec for spec in _RAW_CAPABILITY_SPECS}
)


def _parse_explicit_cap_env(name: str, raw: str | None) -> bool | None:
    """Parse ``DALTON_CAP_<NAME>``; returns ``None`` when unset or blank."""
    if raw is None:
        return None
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    if parse_env_bool(cleaned):
        return True
    if cleaned in _FALSY_VALUES:
        return False
    logger.warning(
        "Unrecognized boolean value for %s=%r; treating capability as disabled (fail-closed).",
        name,
        raw,
    )
    return False


def _is_concrete_url_env(raw: str | None) -> bool:
    """Return True when a URL env var holds a non-empty value (not an unexpanded ``${...}``)."""
    if raw is None:
        return False
    cleaned = raw.strip()
    if not cleaned:
        return False
    if cleaned.startswith("${") and cleaned.endswith("}"):
        return False
    return True


def _resolve_transcription_storage_configured() -> bool:
    """Check transcription dedicated storage, honoring test patches on ``services.transcriptions``."""
    svc_mod = sys.modules.get("src.dalton.services.transcriptions")
    if svc_mod is not None:
        fn = getattr(svc_mod, "is_transcription_storage_configured", None)
        if callable(fn):
            return bool(fn())
    from src.dalton.transcription_storage import is_transcription_storage_configured

    return bool(is_transcription_storage_configured())


def _legacy_env_override(
    cap: CapabilityId,
    env: Mapping[str, str],
) -> bool | None:
    """Evaluate backward-compatible dedicated env switches (priority 2)."""
    if cap is CapabilityId.TRANSCRIPTION:
        raw = env.get("DALTON_TRANSCRIPTION_ENABLED")
        if raw is None:
            return None
        cleaned = raw.strip().lower()
        if not cleaned:
            return False
        return parse_env_bool(cleaned)

    if cap is CapabilityId.RESEARCHDATA_BRIDGE:
        if _is_concrete_url_env(env.get("DALTON_RESEARCHDATA_URL")) or _is_concrete_url_env(
            env.get("DALTON_BRIDGE_URL")
        ):
            return True
        return None

    if cap is CapabilityId.CHANNEL_GATEWAY:
        if _is_concrete_url_env(env.get("CHANNEL_GATEWAY_URL")):
            return True
        return None

    return None


def effective_capabilities(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    yaml_capabilities: Mapping[str, bool] | None = None,
    conversations_enabled: bool | None = None,
    data_jobs_enabled: bool | None = None,
    dalton_enabled: bool | None = None,
    transcription_storage_configured: bool | None = None,
    host_platform: str | None = None,
    research_host_configured: bool | None = None,
) -> frozenset[CapabilityId]:
    """Compute the active capability set as a pure function (no module-level mutable cache).

    Precedence (highest to lowest):
    1. Explicit ``DALTON_CAP_<CAPABILITY_ID>=true|false``
    2. Legacy dedicated env vars (``DALTON_TRANSCRIPTION_ENABLED``,
       ``DALTON_DATA_JOBS_ENABLED``, ``DALTON_RESEARCHDATA_URL`` /
       ``DALTON_BRIDGE_URL``, ``CHANNEL_GATEWAY_URL``)
    3. Profile-merged YAML config (``dalton.yaml`` / ``dalton.core.yaml``)
    4. Profile defaults (Everflow: on except ``transcription``; Core: all off)

    Dependency rules are applied after raw evaluation: any capability whose
    parent capability or runtime prerequisite (such as dedicated ASR storage
    for ``transcription``) is unsatisfied is forced off.
    """
    from src.dalton.settings import (
        get_dalton_config,
        get_profile_dalton_config,
        get_yaml_capabilities,
        is_dalton_enabled,
    )

    env = os.environ if environ is None else environ

    if dalton_enabled is None:
        if environ is not None and "DALTON_ENABLED" in env:
            dalton_on = parse_env_bool(env["DALTON_ENABLED"])
        else:
            dalton_on = is_dalton_enabled()
    else:
        dalton_on = bool(dalton_enabled)

    if not dalton_on:
        return frozenset()

    active_profile = (
        resolve_profile(
            app_env=env.get("APP_ENV", "") if environ is not None else None,
            dalton_profile=env.get("DALTON_PROFILE", "") if environ is not None else None,
        )
        if profile is None
        else profile
    )

    yaml_caps_map = (
        get_yaml_capabilities(active_profile)
        if yaml_capabilities is None
        else yaml_capabilities
    )

    cfg = None
    if conversations_enabled is None or data_jobs_enabled is None:
        cfg = (
            get_profile_dalton_config(active_profile)
            if profile is not None
            else get_dalton_config()
        )
    conv_yaml = bool(cfg.conversations.enabled) if conversations_enabled is None else bool(conversations_enabled)
    dj_yaml = bool(cfg.data_jobs.enabled) if data_jobs_enabled is None else bool(data_jobs_enabled)

    raw_state: dict[CapabilityId, bool] = {}
    for cap, spec in CAPABILITY_SPECS.items():
        # Priority 1: explicit DALTON_CAP_<NAME>
        explicit = _parse_explicit_cap_env(spec.env_var, env.get(spec.env_var))
        if explicit is not None:
            raw_state[cap] = explicit
            continue

        # Priority 2: legacy dedicated env switches
        legacy = _legacy_env_override(cap, env)
        if legacy is not None:
            raw_state[cap] = legacy
            continue

        # Priority 3: profile-merged YAML config
        if cap.value in yaml_caps_map:
            raw_state[cap] = bool(yaml_caps_map[cap.value])
            continue
        if cap is CapabilityId.CONVERSATION_ARCHIVE:
            raw_state[cap] = conv_yaml
            continue
        if cap is CapabilityId.DATA_JOBS:
            raw_state[cap] = dj_yaml
            continue

        # Priority 4: profile default
        raw_state[cap] = (
            spec.core_default
            if active_profile is DeploymentProfile.CORE
            else spec.everflow_default
        )

    # Dependency closure: disable any capability whose prerequisites are unsatisfied.
    changed = True
    while changed:
        changed = False
        for cap, spec in CAPABILITY_SPECS.items():
            if not raw_state[cap]:
                continue
            if any(not raw_state[dep] for dep in spec.depends_on):
                raw_state[cap] = False
                changed = True

    if raw_state[CapabilityId.ALPHAENGINE]:
        resolved_host_platform = (
            resolve_host_platform(profile=active_profile, environ=env)
            if host_platform is None
            else resolve_host_platform(
                profile=active_profile,
                environ={"DALTON_HOST_PLATFORM": host_platform},
            )
        )
        if resolved_host_platform != HOST_PLATFORM_MACOS:
            raw_state[CapabilityId.ALPHAENGINE] = False

    if raw_state[CapabilityId.TRANSCRIPTION]:
        storage_ok = (
            _resolve_transcription_storage_configured()
            if transcription_storage_configured is None
            else bool(transcription_storage_configured)
        )
        if not storage_ok:
            raw_state[CapabilityId.TRANSCRIPTION] = False

    if raw_state[CapabilityId.BBG]:
        research_host_ok = (
            is_batch3_connectors_enabled(profile=active_profile, environ=env)
            if research_host_configured is None
            else bool(research_host_configured)
        )
        if not research_host_ok:
            raw_state[CapabilityId.BBG] = False

    return frozenset(cap for cap, enabled in raw_state.items() if enabled)


def has_capability(
    cap: CapabilityId | str,
    *,
    capabilities: frozenset[CapabilityId] | None = None,
) -> bool:
    """Return True iff ``cap`` is enabled in the active deployment."""
    cap_id = cap if isinstance(cap, CapabilityId) else CapabilityId(str(cap).strip())
    active = effective_capabilities() if capabilities is None else capabilities
    return cap_id in active


def is_ops_jobs_enabled(
    *,
    capabilities: frozenset[CapabilityId] | None = None,
) -> bool:
    """Return True when read-only ops jobs (status and prompt hints) are enabled.

    Follows ``CapabilityId.DATA_JOBS`` (Everflow defaults on, Core defaults off).
    """
    return has_capability(CapabilityId.DATA_JOBS, capabilities=capabilities)


PERSONAL_INTEGRATION_CAPABILITIES: tuple[CapabilityId, ...] = (
    CapabilityId.GOOGLE_CALENDAR,
    CapabilityId.FEISHU_CALENDAR,
    CapabilityId.FEISHU_MAIL,
    CapabilityId.GOOGLE_GMAIL,
)

_PERSONAL_INTEGRATION_CAP_MAP: Mapping[tuple[str, str], CapabilityId] = MappingProxyType(
    {
        ("google", "calendar"): CapabilityId.GOOGLE_CALENDAR,
        ("feishu", "calendar"): CapabilityId.FEISHU_CALENDAR,
        ("feishu", "mail"): CapabilityId.FEISHU_MAIL,
        ("google", "mail"): CapabilityId.GOOGLE_GMAIL,
    }
)


def personal_integration_capability(provider: str, service: str) -> CapabilityId | None:
    """Map ``(provider, service)`` to its single personal integration ``CapabilityId`` (§6)."""
    return _PERSONAL_INTEGRATION_CAP_MAP.get(
        (str(provider or "").strip().lower(), str(service or "").strip().lower())
    )


def is_langsmith_tracing_active(
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True when LangSmith tracing is enabled via env vars, runtime context, or config."""
    env = os.environ if environ is None else environ
    for key in (
        "LANGSMITH_TRACING",
        "LANGSMITH_TRACING_V2",
        "LANGCHAIN_TRACING_V2",
        "LANGCHAIN_TRACING",
    ):
        raw = env.get(key)
        if parse_env_bool(raw):
            return True
    if environ is None:
        try:
            from langchain_core.tracers.context import (
                _tracing_v2_is_enabled,
                tracing_v2_callback_var,
            )

            if _tracing_v2_is_enabled() or tracing_v2_callback_var.get() is not None:
                return True
        except Exception:
            pass
        try:
            from src.config.settings import is_langsmith_tracing_enabled

            if is_langsmith_tracing_enabled():
                return True
        except Exception:
            pass
    return False


def is_connector_service_ready(
    provider_summary: Mapping[str, Any] | None,
    service: str,
) -> bool:
    """Return whether ``service`` (``calendar`` or ``mail``) is ready on ``provider_summary``.

    LangSmith tracing mutual exclusion applies only to ``calendar``; ``mail``
    readiness depends strictly on provider OAuth/origin/encryption setup.
    """
    if not isinstance(provider_summary, Mapping):
        return False
    norm_service = str(service or "").strip().lower()
    services_map = provider_summary.get("services")
    if isinstance(services_map, Mapping):
        svc_info = services_map.get(norm_service)
        if isinstance(svc_info, Mapping) and "ready" in svc_info:
            return bool(svc_info["ready"])
    if not bool(provider_summary.get("ready")):
        return False
    if norm_service == "calendar" and bool(
        provider_summary.get("langsmith_tracing_enabled")
    ):
        return False
    return True


def get_connector_providers_summary() -> dict[str, dict[str, Any]]:
    """Return a redacted readiness summary for personal integration providers (§6).

    Reads deployment credentials exclusively via ``get_credential_group(...)`` and
    never includes secret values or client secrets.
    """
    from src.dalton.deployment_credentials.redirect_uri import (
        google_redirect_uri_eligible,
    )
    from src.dalton.deployment_credentials.snapshot import get_credential_group
    from src.dalton.settings import get_dalton_public_app_url
    from src.config.encryption import encryption_configured

    public_url = get_dalton_public_app_url().strip()
    enc_ok = bool(encryption_configured())
    langsmith_tracing_on = is_langsmith_tracing_active()
    g_group = get_credential_group("google_oauth")
    g_uri_ok, g_uri_reason = google_redirect_uri_eligible(public_url)
    f_group = get_credential_group("feishu_app")
    f_event = get_credential_group("feishu_event")
    f_event_dual_ready = bool(
        f_event.ready
        and str(f_event.values.get("DALTON_FEISHU_ENCRYPT_KEY") or "").strip()
        and str(f_event.values.get("DALTON_FEISHU_VERIFICATION_TOKEN") or "").strip()
    )
    g_base_ready = bool(g_group.ready and g_uri_ok and enc_ok)
    f_base_ready = bool(f_group.ready and bool(public_url) and enc_ok)

    return {
        "google": {
            "credentials_ready": bool(g_group.ready),
            "source": g_group.source,
            "redirect_uri_eligible": bool(g_uri_ok),
            "redirect_uri_reason": g_uri_reason,
            "encryption_configured": enc_ok,
            "langsmith_tracing_enabled": langsmith_tracing_on,
            "ready": g_base_ready,
            "services": {
                "calendar": {
                    "ready": bool(g_base_ready and not langsmith_tracing_on),
                    "langsmith_tracing_enabled": langsmith_tracing_on,
                },
                "mail": {
                    "ready": g_base_ready,
                    "langsmith_tracing_enabled": False,
                },
            },
        },
        "feishu": {
            "credentials_ready": bool(f_group.ready),
            "source": f_group.source,
            "event_credentials_ready": f_event_dual_ready,
            "public_url_configured": bool(public_url),
            "encryption_configured": enc_ok,
            "langsmith_tracing_enabled": langsmith_tracing_on,
            "ready": f_base_ready,
            "services": {
                "calendar": {
                    "ready": bool(f_base_ready and not langsmith_tracing_on),
                    "langsmith_tracing_enabled": langsmith_tracing_on,
                },
                "mail": {
                    "ready": f_base_ready,
                    "langsmith_tracing_enabled": False,
                },
            },
        },
    }


def _serialize_extra_plugin_specs_for_fingerprint(specs: Iterable[Any]) -> str:
    """Return deterministic compact JSON for enabled extra plugin declarations."""
    entries: list[dict[str, Any]] = []
    for spec in sorted(specs, key=lambda s: (str(s.plugin_name), str(s.dir_name))):
        rc = spec.research_connector
        dm = spec.data_map
        entries.append(
            {
                "plugin_name": spec.plugin_name,
                "connector_tier": spec.connector_tier,
                "trusted_provenance_servers": sorted(spec.trusted_provenance_servers),
                "mcp_servers": sorted(spec.mcp_servers),
                "research_connector": (
                    {
                        "route_id": rc.route_id,
                        "server_name": rc.server_name,
                        "role": rc.role,
                        "prefixes": list(rc.prefixes),
                        "probe_operation": rc.probe_operation,
                        "image_source": rc.image_source,
                    }
                    if rc is not None
                    else None
                ),
                "data_map": (
                    {
                        "id": dm.id,
                        "category": dm.category,
                        "title": dm.title,
                        "rules": dm.rules,
                        "description": dm.description,
                        "include_in_all": dm.include_in_all,
                    }
                    if dm is not None
                    else None
                ),
                **(
                    {"image_source": True, "image_source_id": str(getattr(spec, "image_source_id", "") or "")}
                    if rc is None and getattr(spec, "image_source", False) and getattr(spec, "image_source_id", "")
                    else {}
                ),
            }
        )
    return json.dumps(entries, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def capabilities_fingerprint(
    capabilities: frozenset[CapabilityId] | None = None,
) -> str:
    """Return a deterministic 16-char hex digest of enabled capabilities and connector provider readiness (§6)."""
    active = effective_capabilities() if capabilities is None else capabilities
    canonical_caps = ",".join(sorted(cap.value for cap in active))
    providers = get_connector_providers_summary()
    canonical_providers = ",".join(
        f"{name}:{int(bool(info.get('ready')))}:{int(bool(info.get('event_credentials_ready', False)))}:{int(bool(info.get('langsmith_tracing_enabled', False)))}"
        for name, info in sorted(providers.items())
    )
    canonical = f"{canonical_caps}|connectors={canonical_providers}"
    enabled_extra = enabled_extra_plugin_dalton_specs()
    if enabled_extra:
        canonical_extra = _serialize_extra_plugin_specs_for_fingerprint(enabled_extra)
        canonical = f"{canonical}|extra_plugins={canonical_extra}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def active_feature_skill(feature: str, allowed: set[str] | None = None) -> str | None:
    """The built-in skill offered for *feature* (a skill's declared ``feature``), or
    None. A deployment switch (``system_gate``) decides which skills are on; with
    *allowed* (the turn's skill names, after the user's own disables and opt-ins)
    only those count. An upstream skill that is on wins over a Dalton skill
    declaring the same feature."""
    from harness.agent.middleware.skills.dalton_registry import DALTON_SKILL_DEFINITIONS
    from harness.agent.middleware.skills.registry import builtin_skills

    candidates = [
        name
        for name, skill in builtin_skills().items()
        if skill.feature == feature
        and (skill.system_gate is None or skill.system_gate())
        and (allowed is None or name in allowed)
    ]
    candidates.sort(key=lambda name: name in DALTON_SKILL_DEFINITIONS)
    return candidates[0] if candidates else None


def substitute_feature_skill(name: str, allowed: set[str] | None = None) -> str:
    """For a built-in skill that declares a ``feature``, the skill this turn uses for
    that feature (``active_feature_skill``), whichever of them the client named: a
    client that sends the generic or a stale name still gets the right one. *name*
    is kept when nothing is usable, and the turn's registry then drops it."""
    from harness.agent.middleware.skills.registry import builtin_skills

    skill = builtin_skills().get(name)
    if skill is None or not skill.feature:
        return name
    return active_feature_skill(skill.feature, allowed) or name


def get_capabilities_payload() -> dict[str, Any]:
    """Build the read-only ``GET /api/v1/dalton/capabilities`` response payload."""
    from src.config.env import LANGALPHA_DATA_ENABLED
    from src.dalton.settings import (
        get_brand_name,
        is_artifact_publishing_enabled,
        is_dalton_enabled,
    )

    profile = resolve_profile()
    caps = effective_capabilities(profile=profile)
    brand_name = get_brand_name()
    connector_providers = get_connector_providers_summary()
    return {
        "profile": profile.value,
        "capabilities": sorted(cap.value for cap in caps),
        "connector_providers": connector_providers,
        "fingerprint": capabilities_fingerprint(caps),
        "brand_name": brand_name,
        "brand": {
            "name": brand_name,
        },
        "ticker_logos": bool(LANGALPHA_DATA_ENABLED),
        "market_enabled": True,
        # File and chart comments share the publishing switch; the UI hides them when off.
        "artifact_comments": bool(is_artifact_publishing_enabled()),
        # Completed-run delivery-failure dismiss is backed by Dalton's execution delivery hook.
        "delivery_dismiss_supported": bool(is_dalton_enabled()),
        # The skill the chat's market-watch toggle sends, from the skills' declared feature.
        "market_watch_skill": active_feature_skill("market_watch"),
    }


def require_personal_integration_capability(
    provider: str | None,
    service: str | None,
    *,
    mode: str = "connect",
    has_existing_records: bool = False,
    allow_feishu_event_configured: bool = False,
) -> CapabilityId | None:
    """Enforce per-service personal integration capability & runtime readiness (§6 item 1).

    - ``mode == "connect"``: requires the exact single ``CapabilityId`` for
      ``(provider, service)`` to be enabled (404 if disabled) AND runtime
      credentials / public origin / encryption to be ready (503
      ``personal_integrations_not_ready`` with explicit admin-configuration
      guidance when not ready).
    - ``mode == "manage"``: requires Dalton enabled (404 otherwise); always
      allows access when any personal integration capability is enabled, when
      ``has_existing_records`` is True (so users can disconnect/retry revokes
      even after an admin disables a capability), or when
      ``allow_feishu_event_configured`` is True and ``feishu_event`` credentials
      are ready.
    """
    from fastapi import HTTPException
    from src.dalton.settings import is_dalton_enabled

    if not is_dalton_enabled():
        raise HTTPException(status_code=404, detail="Dalton mode disabled")

    active = effective_capabilities()
    if mode == "manage":
        if any(cap in active for cap in PERSONAL_INTEGRATION_CAPABILITIES):
            return (
                personal_integration_capability(provider, service)
                if provider and service
                else None
            )
        if has_existing_records:
            return (
                personal_integration_capability(provider, service)
                if provider and service
                else None
            )
        if allow_feishu_event_configured:
            providers = get_connector_providers_summary()
            if providers["feishu"]["event_credentials_ready"]:
                return None
        raise HTTPException(
            status_code=404,
            detail="Personal integration capabilities are not enabled",
        )

    if mode != "connect":
        raise ValueError(f"Unsupported mode for require_personal_integration_capability: {mode!r}")

    if not provider or not service:
        raise HTTPException(status_code=400, detail="Provider and service are required")

    cap = personal_integration_capability(provider, service)
    if cap is None:
        raise HTTPException(
            status_code=404,
            detail=f"Unsupported personal integration '{provider}/{service}'",
        )
    if cap not in active:
        raise HTTPException(
            status_code=404,
            detail=f"Capability '{cap.value}' is not enabled",
        )

    norm_provider = str(provider).strip().lower()
    norm_service = str(service).strip().lower()
    summary = get_connector_providers_summary().get(norm_provider)
    if not is_connector_service_ready(summary, norm_service):
        if (
            norm_service == "calendar"
            and summary
            and summary.get("langsmith_tracing_enabled")
        ):
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "personal_integrations_not_ready",
                    "reason": "langsmith_tracing_enabled",
                    "message": "当前部署开启了调用追踪，个人日历不可用。",
                    "provider": norm_provider,
                    "service": norm_service,
                    "missing": ["langsmith_tracing_disabled"],
                },
            )
        missing: list[str] = []
        if not summary or not summary.get("credentials_ready"):
            missing.append("oauth_credentials")
        if norm_provider == "google" and (not summary or not summary.get("redirect_uri_eligible")):
            missing.append(
                f"redirect_uri:{(summary or {}).get('redirect_uri_reason') or 'https_required'}"
            )
        if norm_provider == "feishu" and (not summary or not summary.get("public_url_configured")):
            missing.append("public_app_url")
        if not summary or not summary.get("encryption_configured"):
            missing.append("encryption_key")
        raise HTTPException(
            status_code=503,
            detail={
                "code": "personal_integrations_not_ready",
                "message": "管理员尚未完成该个人集成的 OAuth 凭据或加密环境配置，请先在「部署设置 → 集成凭据」配置后再连接。",
                "provider": norm_provider,
                "service": norm_service,
                "missing": missing,
            },
        )
    return cap


def require_capability(*caps: CapabilityId) -> None:
    """Raise HTTP 404 when Dalton or any required capability is disabled."""
    from fastapi import HTTPException
    from src.dalton.settings import is_dalton_enabled

    if not is_dalton_enabled():
        raise HTTPException(status_code=404, detail="Dalton mode disabled")
    active = effective_capabilities()
    for cap in caps:
        if cap not in active:
            raise HTTPException(
                status_code=404,
                detail=f"Capability '{cap.value}' is not enabled",
            )


def require_subscription_oauth_enabled() -> None:
    """Raise HTTP 404 when Dalton is enabled and ``native_oauth_sync`` is disabled.

    Gates upstream subscription OAuth endpoints (``/api/v1/oauth/{codex,claude,grok}/*``)
    in Core deployments where subscription sign-ins are disabled and all ``*-oauth``
    models are pruned from the catalog. When Dalton is disabled (upstream OSS),
    returns without error so upstream behavior is unchanged.
    """
    from fastapi import HTTPException
    from src.dalton.settings import is_dalton_enabled

    if not is_dalton_enabled():
        return
    if not has_capability(CapabilityId.NATIVE_OAUTH_SYNC):
        raise HTTPException(
            status_code=404,
            detail="Subscription OAuth sign-in is disabled in this deployment",
        )


def require_capability_dep(*caps: CapabilityId) -> Callable[[], None]:
    """Return a FastAPI ``Depends(...)`` guard enforcing ``require_capability(*caps)``."""

    def _guard() -> None:
        require_capability(*caps)

    _guard.__name__ = "require_" + "_and_".join(c.value for c in caps)
    return _guard


def platform_to_channel_capability(platform: str | None) -> CapabilityId | None:
    """Map a channel platform identifier (``feishu`` / ``discord`` / ``weixin``) to its sub-capability."""
    cleaned = str(platform or "").strip().lower()
    if cleaned == "feishu":
        return CapabilityId.CHANNEL_FEISHU
    if cleaned == "discord":
        return CapabilityId.CHANNEL_DISCORD
    if cleaned in ("weixin", "wechat"):
        return CapabilityId.CHANNEL_WEIXIN
    return None


def require_channel_platform_capability(platform: str | None) -> None:
    """Enforce ``channel_gateway`` plus the platform's channel capability (raises HTTP 404 when off)."""
    cap = platform_to_channel_capability(platform)
    if cap is not None:
        require_capability(CapabilityId.CHANNEL_GATEWAY, cap)
    else:
        require_capability(CapabilityId.CHANNEL_GATEWAY)


def channel_target_capability(
    target: str,
    *,
    channel: str | None = None,
) -> CapabilityId | None:
    """Map a notification target prefix or channel name to its sub-capability."""
    lowered = str(target or "").strip().lower()
    if lowered.startswith("feishu:"):
        return CapabilityId.CHANNEL_FEISHU
    if lowered.startswith("discord:"):
        return CapabilityId.CHANNEL_DISCORD
    if lowered.startswith(("weixin:", "wechat:")):
        return CapabilityId.CHANNEL_WEIXIN
    return platform_to_channel_capability(channel)


_CHANNEL_CAPABILITY_BY_NAME: Mapping[str, CapabilityId] = MappingProxyType(
    {
        "feishu": CapabilityId.CHANNEL_FEISHU,
        "discord": CapabilityId.CHANNEL_DISCORD,
        "weixin": CapabilityId.CHANNEL_WEIXIN,
        "wechat": CapabilityId.CHANNEL_WEIXIN,
    }
)


def disabled_channel_names() -> list[str]:
    """Return sorted lowercase channel names whose capability is currently disabled."""
    caps = effective_capabilities()
    gateway_on = CapabilityId.CHANNEL_GATEWAY in caps
    return sorted(
        ch
        for ch, cap in _CHANNEL_CAPABILITY_BY_NAME.items()
        if not gateway_on or cap not in caps
    )


def is_channel_target_enabled(
    target: str,
    *,
    channel: str | None = None,
) -> bool:
    """Return True when channel gateway and (if applicable) the target's channel capability are enabled."""
    caps = effective_capabilities()
    if CapabilityId.CHANNEL_GATEWAY not in caps:
        return False
    sub = channel_target_capability(target, channel=channel)
    if sub is not None and sub not in caps:
        return False
    return True


def is_messaging_gateway_allowed() -> bool:
    """Return True when ``channel_gateway`` allows generic messaging tools and ``gateway_request()``."""
    return has_capability(CapabilityId.CHANNEL_GATEWAY)


# ---------------------------------------------------------------------------
# Built-in MCP server & data-map route capability bindings
# ---------------------------------------------------------------------------

CapabilityRequirement = CapabilityId | tuple[CapabilityId, ...] | None

# Internal research source capabilities that may power `dalton_research_all` (OR semantics).
INTERNAL_RESEARCH_CAPABILITIES: tuple[CapabilityId, ...] = (
    CapabilityId.COMPANY_WIKI,
    CapabilityId.SALES_NOTES,
    CapabilityId.TMTB,
    CapabilityId.FUNDA_AI,
    CapabilityId.GUIDEPOINT,
    CapabilityId.ALPHAENGINE,
)

# Private commercial connector bundles loaded only via `DALTON_EXTRA_PLUGINS_DIR`
# (never shipped under public `plugins/` or in Standalone Core releases).
EXTRA_ONLY_BUNDLED_PLUGINS: frozenset[str] = frozenset(
    {
        "dalton-guidepoint",
        "dalton-sales-notes",
        "dalton-tmtb",
        "dalton-funda-ai",
        "dalton-bbg",
        "dalton-alphaengine",
        "dalton-office",
        "dalton-estimates",
        "dalton-cnhk",
        "dalton-market-regime",
        "dalton-community",
    }
)


def is_capability_requirement_satisfied(
    req: CapabilityRequirement,
    active: frozenset[CapabilityId],
) -> bool:
    """Evaluate a capability binding: ``None`` -> True; single -> AND; tuple -> OR (any enabled)."""
    if req is None:
        return True
    if isinstance(req, tuple):
        return any(cap in active for cap in req)
    return req in active


def has_any_research_connector_capability(
    capabilities: frozenset[CapabilityId] | None = None,
) -> bool:
    """Return True iff at least one internal research source capability is enabled."""
    active = effective_capabilities() if capabilities is None else capabilities
    if any(cap in active for cap in INTERNAL_RESEARCH_CAPABILITIES):
        return True
    return bool(extra_research_connector_specs())


MCP_SERVER_CAPABILITY_MAP: Mapping[str, CapabilityRequirement] = MappingProxyType(
    {
        "researchdata": CapabilityId.RESEARCHDATA_BRIDGE,
        "dalton_sec": CORE_CAPABILITY,
        "dalton_macro": CORE_CAPABILITY,
        "dalton_company_wiki": CapabilityId.COMPANY_WIKI,
        "dalton_research_all": INTERNAL_RESEARCH_CAPABILITIES,
        "dalton_guidepoint": CapabilityId.GUIDEPOINT,
        "dalton_sales_notes": CapabilityId.SALES_NOTES,
        "dalton_tmtb": CapabilityId.TMTB,
        "dalton_funda_ai": CapabilityId.FUNDA_AI,
        "dalton_bbg": CapabilityId.BBG,
        "dalton_alphaengine": CapabilityId.ALPHAENGINE,
        "dalton_office": CapabilityId.FUND_AUTOMATIONS,
        "dalton_estimates": CapabilityId.ESTIMATES,
        "dalton_cnhk": CapabilityId.CN_HK,
        "dalton_market_regime": CapabilityId.DATA_JOBS,
        "dalton_community": CapabilityId.COMMUNITY_SOURCES,
        "dalton_discord_history": CapabilityId.CHANNEL_DISCORD,
        "price_data": CORE_CAPABILITY,
        "fundamentals": CORE_CAPABILITY,
        "macro": CORE_CAPABILITY,
        "options": CORE_CAPABILITY,
        "yf_price": CORE_CAPABILITY,
        "yf_fundamentals": CORE_CAPABILITY,
        "yf_analysis": CORE_CAPABILITY,
        "yf_market": CORE_CAPABILITY,
        "tickertick": CORE_CAPABILITY,
        "x_api": CORE_CAPABILITY,
        "scrape": CORE_CAPABILITY,
        "firecrawl": CORE_CAPABILITY,
    }
)

# Canonical bundled plugin registry: every shipped package under `plugins/`
# (and commercial extra bundles loaded via `DALTON_EXTRA_PLUGINS_DIR`) must be
# explicitly classified as CORE_CAPABILITY (None), a CapabilityId, or an OR tuple.
BUNDLED_PLUGIN_CAPABILITY_MAP: Mapping[str, CapabilityRequirement] = MappingProxyType(
    {
        "alternative-data": CORE_CAPABILITY,
        "dalton": CORE_CAPABILITY,
        "dalton-data": CapabilityId.RESEARCHDATA_BRIDGE,
        "dalton-sec": CORE_CAPABILITY,
        "dalton-macro": CORE_CAPABILITY,
        "dalton-company-wiki": CapabilityId.COMPANY_WIKI,
        "dalton-research-all": INTERNAL_RESEARCH_CAPABILITIES,
        "dalton-guidepoint": CapabilityId.GUIDEPOINT,
        "dalton-sales-notes": CapabilityId.SALES_NOTES,
        "dalton-tmtb": CapabilityId.TMTB,
        "dalton-funda-ai": CapabilityId.FUNDA_AI,
        "dalton-bbg": CapabilityId.BBG,
        "dalton-alphaengine": CapabilityId.ALPHAENGINE,
        "dalton-office": CapabilityId.FUND_AUTOMATIONS,
        "dalton-estimates": CapabilityId.ESTIMATES,
        "dalton-cnhk": CapabilityId.CN_HK,
        "dalton-market-regime": CapabilityId.DATA_JOBS,
        "dalton-community": CapabilityId.COMMUNITY_SOURCES,
        "dalton-discord-history": CapabilityId.CHANNEL_DISCORD,
        "firecrawl": CORE_CAPABILITY,
        "langalpha-deliverables": CORE_CAPABILITY,
        "langalpha-market-data": CORE_CAPABILITY,
        "langalpha-research": CapabilityId.UPSTREAM_RESEARCH_SKILLS,
        "langalpha-service": CORE_CAPABILITY,
        "yfinance": CORE_CAPABILITY,
    }
)


# Batch 3 split MCP servers / bundled plugins: enabled by default in Core
# (subject to their capability requirement), and opted-in in Everflow only once
# `DALTON_RESEARCH_HOST_URL` (or `DALTON_RESEARCH_HOST_BASE_URL`) is explicitly
# set in `.env` during cutover (§0.2 #6 single authoritative handler).
BATCH3_CONNECTOR_MCP_SERVERS: frozenset[str] = frozenset(
    {
        "dalton_macro",
        "dalton_company_wiki",
        "dalton_research_all",
        "dalton_guidepoint",
        "dalton_sales_notes",
        "dalton_tmtb",
        "dalton_funda_ai",
        "dalton_bbg",
    }
)

BATCH3_CONNECTOR_BUNDLED_PLUGINS: frozenset[str] = frozenset(
    {
        "dalton-macro",
        "dalton-company-wiki",
        "dalton-research-all",
        "dalton-guidepoint",
        "dalton-sales-notes",
        "dalton-tmtb",
        "dalton-funda-ai",
        "dalton-bbg",
    }
)

# Batch 3 legacy bridge routes migrated to split connectors / `dalton-research-host`
# once `is_batch3_connectors_enabled()` is True (§6.4b (1) #3).
BATCH3_CUTOVER_BRIDGE_ROUTES: frozenset[str] = frozenset(
    {
        "sec",
        "fred",
        "treasury",
        "company-wiki",
        "guidepoint",
        "sales-notes",
        "sales-mail",
        "tmtb",
        "funda-ai",
        "all",
    }
)

BATCH3_CUTOVER_INGEST_TARGETS: frozenset[str] = frozenset(
    {
        "wiki",
        "sales-notes",
    }
)

# Batch 4 split MCP servers / bundled plugins: opt-in in Everflow via
# `DALTON_BATCH4_CONNECTORS_ENABLED=true` + `DALTON_BRIDGE_MCP_MODE=forward_migrated|discord_only`
# (§6.5 (3) #1). `dalton_discord_history` is hosted on `dalton-channel-gateway` and decoupled
# from Batch 4 cutover state (gated solely on `CapabilityId.CHANNEL_DISCORD` + valid HTTP(S)
# `DALTON_DISCORD_HISTORY_MCP_URL`).
BATCH4_COMMERCIAL_MCP_SERVERS: frozenset[str] = frozenset(
    {
        "dalton_alphaengine",
        "dalton_office",
        "dalton_estimates",
        "dalton_cnhk",
        "dalton_market_regime",
        "dalton_community",
    }
)

BATCH4_COMMERCIAL_BUNDLED_PLUGINS: frozenset[str] = frozenset(
    {
        "dalton-alphaengine",
        "dalton-office",
        "dalton-estimates",
        "dalton-cnhk",
        "dalton-market-regime",
        "dalton-community",
    }
)

BATCH4_CONNECTOR_MCP_SERVERS: frozenset[str] = BATCH4_COMMERCIAL_MCP_SERVERS

BATCH4_CONNECTOR_BUNDLED_PLUGINS: frozenset[str] = BATCH4_COMMERCIAL_BUNDLED_PLUGINS

# The 18 host-side MCP sub-routes forwarded from `:8960/mcp` to `:8951/mcp/<connector>`
# during the Batch 4 observation window (`DALTON_BRIDGE_MCP_MODE=forward_migrated`).
BATCH4_HOST_FORWARD_ROUTES: frozenset[str] = frozenset(
    {
        # Batch 3b (7 routes)
        "company-wiki",
        "guidepoint",
        "sales-notes",
        "sales-mail",
        "tmtb",
        "funda-ai",
        "all",
        # Batch 4 (11 routes)
        "alphaengine",
        "transcript",
        "tmeet",
        "gcal",
        "estimates",
        "cn-hk",
        "market-regime",
        "xueqiu",
        "employee",
        "last30days",
        "x-timeline",
    }
)

BATCH4_STDIO_PUBLIC_ROUTES: frozenset[str] = frozenset({"sec", "fred", "treasury"})

# Built-in Core / Batch 3b host-side connector route IDs (`/mcp/<route_id>`) that
# extra plugin manifests must never override or disable.
BUILTIN_RESEARCH_HOST_CONNECTOR_ROUTES: frozenset[str] = frozenset(
    {
        "company-wiki",
        "guidepoint",
        "sales-notes",
        "tmtb",
        "funda-ai",
        "federated",
        "bbg",
    }
)

# Batch 4 host-side connector route IDs (`/mcp/<route_id>`) and internal routes
# (`/internal/<subpath>`) that MUST NOT be registered or served during `b3b_steady`
# or `cutover_mode_conflict` (§6.5 (3) #1).
BATCH4_HOST_CONNECTOR_ROUTES: frozenset[str] = frozenset(
    {
        "alphaengine",
        "office",
        "estimates",
        "cnhk",
        "market-regime",
        "community",
    }
)

BATCH4_HOST_INTERNAL_ROUTES: frozenset[str] = frozenset(
    {
        "tracker-calendar/runtime-info",
        "tracker-calendar/legacy-gws",
    }
)

VALID_BRIDGE_MCP_MODES: frozenset[str] = frozenset({"full", "forward_migrated", "discord_only"})


class ConnectorCutoverState(StrEnum):
    """Canonical connector cutover state shared across backend, `:8951`, and `:8960` (§6.5 (3) #1)."""

    B3B_STEADY = "b3b_steady"
    B4_FORWARDING = "b4_forwarding"
    B4_DISCORD_ONLY = "b4_discord_only"
    CORE_SPLIT_PUBLIC = "core_split_public"
    CUTOVER_MODE_CONFLICT = "cutover_mode_conflict"


# Profile, capability, and cutover control keys that MUST reside exclusively in
# the shared repository `.env` (never in host service credential files).
CAPABILITY_CONTROL_ENV_KEYS: frozenset[str] = frozenset(
    {
        "APP_ENV",
        "DALTON_PROFILE",
        "DALTON_HOST_PLATFORM",
        "DALTON_ENABLED",
        "DALTON_RESEARCH_HOST_URL",
        "DALTON_RESEARCH_HOST_BASE_URL",
        "DALTON_BATCH4_CONNECTORS_ENABLED",
        "DALTON_BRIDGE_MCP_MODE",
    }
)


def is_capability_control_env_key(key: str | None) -> bool:
    """Return True if ``key`` controls deployment profile, capabilities, or cutover state."""
    cleaned = str(key or "").strip()
    if not cleaned:
        return False
    return cleaned in CAPABILITY_CONTROL_ENV_KEYS or cleaned.startswith("DALTON_CAP_")


def load_deployment_capability_env(
    *,
    repo_env_file: Path | str | None = None,
    service_env_file: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
    allowed_service_keys: Collection[str] | None = None,
    loaded_files: list[Path] | None = None,
) -> dict[str, str]:
    """Merge deployment capability and host service environment in one canonical order.

    Precedence (highest to lowest, §6.4b (1) #1):
      1. Explicit process environment variables (``environ`` or ``os.environ``).
      2. Shared repository root ``.env`` via ``src.dalton.config_env.load_shared_dotenv``
         (supports ``DALTON_REPO_ENV_FILE`` / ``DALTON_DOTENV_PATH`` and ``PYTHON_DOTENV_DISABLED``).
      3. Optional host-side private service credential file (e.g.
         ``~/.config/dalton/research-host.env`` or ``~/.config/dalton/researchdata-bridge.env``).
         Profile, capability, and cutover control keys (``is_capability_control_env_key``)
         are ALWAYS ignored from ``service_env_file`` with a warning so services can never
         diverge from the shared repository ``.env``.
    """
    from src.dalton.config_env import load_shared_dotenv, parse_and_resolve_dotenv

    merged: dict[str, str] = dict(os.environ if environ is None else environ)
    shared_loaded = load_shared_dotenv(repo_env_file, environ=merged)
    if shared_loaded is not None and loaded_files is not None:
        loaded_files.append(shared_loaded)

    svc_raw = str(service_env_file).strip() if service_env_file is not None else ""
    if svc_raw:
        svc_path = Path(svc_raw).expanduser()
        if svc_path.is_file():
            resolved_svc = svc_path.resolve()
            parsed_svc = parse_and_resolve_dotenv(
                resolved_svc,
                base_env=merged,
                override=False,
            )
            allowed_set = (
                frozenset(str(k).strip() for k in allowed_service_keys if str(k).strip())
                if allowed_service_keys is not None
                else None
            )
            for raw_k, val in parsed_svc.items():
                key = str(raw_k or "").strip()
                if not key:
                    continue
                if is_capability_control_env_key(key):
                    logger.warning(
                        "Ignoring capability/profile/cutover control key %r in service env file %s "
                        "(control keys must be defined only in shared repository .env)",
                        key,
                        resolved_svc,
                    )
                    continue
                if allowed_set is not None and key not in allowed_set:
                    logger.warning(
                        "Ignoring non-allowlisted key %r in service env file %s",
                        key,
                        resolved_svc,
                    )
                    continue
                merged.setdefault(key, val)
            if loaded_files is not None:
                loaded_files.append(resolved_svc)

    return merged


def find_capability_env_conflicts(
    *,
    repo_env_file: Path | str | None = None,
    service_env_file: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
    extra_sources: Mapping[str, Mapping[str, str]] | None = None,
    expected_bridge_env_file: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Detect profile/capability/cutover env overrides and host routing conflicts (§6.4b (1) #1).

    Checks:
      1. Any capability/profile/cutover control key placed in ``service_env_file``.
      2. Process env (``environ``) or ``extra_sources`` (e.g. ``launchctl getenv``,
         loaded ``.plist`` ``EnvironmentVariables``, running host processes) overriding
         control keys relative to ``repo_env_file``.
      3. ``DALTON_BRIDGE_ENV_FILE`` resolving to an unexpected path (while allowing the
         canonical resolved ``~/.config/dalton/researchdata-bridge.env`` path).
      4. ``DALTON_GUIDEPOINT_MCP_URL`` injected in ``extra_sources`` or overriding
         ``service_env_file``.
    """
    from src.dalton.config_env import parse_and_resolve_dotenv, resolve_shared_dotenv_path

    conflicts: list[dict[str, Any]] = []
    proc_env: Mapping[str, str] = os.environ if environ is None else environ

    repo_vals: dict[str, str] = {}
    resolved_repo = resolve_shared_dotenv_path(repo_env_file, environ=proc_env)
    if resolved_repo is not None and resolved_repo.is_file():
        repo_vals = parse_and_resolve_dotenv(resolved_repo, base_env={}, override=True)

    svc_vals: dict[str, str] = {}
    resolved_svc: Path | None = None
    if service_env_file is not None and str(service_env_file).strip():
        cand_svc = Path(service_env_file).expanduser()
        if cand_svc.is_file():
            resolved_svc = cand_svc.resolve()
            svc_vals = parse_and_resolve_dotenv(resolved_svc, base_env={}, override=True)
            for key, val in sorted(svc_vals.items()):
                if is_capability_control_env_key(key):
                    conflicts.append(
                        {
                            "source": f"service_env:{resolved_svc}",
                            "key": key,
                            "value": val,
                            "repo_value": repo_vals.get(key),
                            "reason": "control_key_in_service_env",
                        }
                    )

    expected_bridge_path = (
        Path(expected_bridge_env_file).expanduser().resolve()
        if expected_bridge_env_file is not None and str(expected_bridge_env_file).strip()
        else (Path.home() / ".config" / "dalton" / "researchdata-bridge.env").resolve()
    )

    def _scan_mapping(source_name: str, mapping: Mapping[str, str], *, is_external: bool) -> None:
        for key, raw_val in sorted(mapping.items()):
            val = str(raw_val or "").strip()
            if is_capability_control_env_key(key):
                repo_val = repo_vals.get(key)
                if repo_val is not None and val != str(repo_val).strip():
                    conflicts.append(
                        {
                            "source": source_name,
                            "key": key,
                            "value": val,
                            "repo_value": str(repo_val).strip(),
                            "reason": "control_key_override",
                        }
                    )
                elif repo_val is None and val and is_external:
                    conflicts.append(
                        {
                            "source": source_name,
                            "key": key,
                            "value": val,
                            "repo_value": None,
                            "reason": "control_key_injected",
                        }
                    )
            elif key == "DALTON_BRIDGE_ENV_FILE" and val:
                actual_path = Path(val).expanduser().resolve()
                if actual_path != expected_bridge_path:
                    conflicts.append(
                        {
                            "source": source_name,
                            "key": key,
                            "value": str(actual_path),
                            "expected_value": str(expected_bridge_path),
                            "reason": "unexpected_bridge_env_file_path",
                        }
                    )
            elif key == "DALTON_GUIDEPOINT_MCP_URL" and val:
                svc_gp = str(svc_vals.get("DALTON_GUIDEPOINT_MCP_URL") or "").strip()
                if is_external or (svc_gp and val != svc_gp):
                    conflicts.append(
                        {
                            "source": source_name,
                            "key": key,
                            "value": val,
                            "service_value": svc_gp or None,
                            "reason": "guidepoint_url_env_override",
                        }
                    )

    _scan_mapping("process_env", proc_env, is_external=False)
    if extra_sources:
        for src_name, src_map in extra_sources.items():
            _scan_mapping(str(src_name), src_map, is_external=True)

    # Validate Batch 4 cutover control key consistency on the merged repo + process env (§6.5 (3) #1).
    effective_check_env = dict(repo_vals)
    effective_check_env.update(proc_env)
    try:
        cutover_state = resolve_connector_cutover_state(environ=effective_check_env)
    except ValueError:
        cutover_state = ConnectorCutoverState.CUTOVER_MODE_CONFLICT
    if cutover_state is ConnectorCutoverState.CUTOVER_MODE_CONFLICT:
        conflicts.append(
            {
                "source": "effective_env",
                "key": "DALTON_BATCH4_CONNECTORS_ENABLED,DALTON_BRIDGE_MCP_MODE",
                "value": (
                    f"enabled={effective_check_env.get('DALTON_BATCH4_CONNECTORS_ENABLED', '')!r},"
                    f"mode={effective_check_env.get('DALTON_BRIDGE_MCP_MODE', '')!r}"
                ),
                "reason": "cutover_mode_conflict",
            }
        )

    return conflicts


def resolve_connector_cutover_state(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> ConnectorCutoverState:
    """Resolve the single authoritative connector cutover state (§6.5 (3) #1).

    - ``DeploymentProfile.CORE`` -> ``core_split_public``.
    - ``DeploymentProfile.EVERFLOW``:
      - ``DALTON_BATCH4_CONNECTORS_ENABLED=false`` (default) + ``DALTON_BRIDGE_MCP_MODE=full`` (default)
        -> ``b3b_steady``.
      - ``true`` + ``forward_migrated`` -> ``b4_forwarding``.
      - ``true`` + ``discord_only`` -> ``b4_discord_only``.
      - Any mismatched combination or invalid value -> ``cutover_mode_conflict`` (fail-closed).
    """
    env = os.environ if environ is None else environ
    active_profile = (
        resolve_profile(
            app_env=env.get("APP_ENV", "") if environ is not None else None,
            dalton_profile=env.get("DALTON_PROFILE", "") if environ is not None else None,
        )
        if profile is None
        else profile
    )
    if active_profile is DeploymentProfile.CORE:
        return ConnectorCutoverState.CORE_SPLIT_PUBLIC

    raw_b4 = env.get("DALTON_BATCH4_CONNECTORS_ENABLED")
    b4_cleaned = str(raw_b4 or "").strip().lower()
    if not b4_cleaned:
        b4_enabled = False
    elif parse_env_bool(b4_cleaned):
        b4_enabled = True
    elif b4_cleaned in _FALSY_VALUES:
        b4_enabled = False
    else:
        return ConnectorCutoverState.CUTOVER_MODE_CONFLICT

    raw_mode = env.get("DALTON_BRIDGE_MCP_MODE")
    mode_cleaned = str(raw_mode or "").strip().lower()
    if not mode_cleaned:
        mcp_mode = "full"
    elif mode_cleaned in VALID_BRIDGE_MCP_MODES:
        mcp_mode = mode_cleaned
    else:
        return ConnectorCutoverState.CUTOVER_MODE_CONFLICT

    if not b4_enabled and mcp_mode == "full":
        return ConnectorCutoverState.B3B_STEADY
    if b4_enabled and mcp_mode == "forward_migrated":
        return ConnectorCutoverState.B4_FORWARDING
    if b4_enabled and mcp_mode == "discord_only":
        return ConnectorCutoverState.B4_DISCORD_ONLY
    return ConnectorCutoverState.CUTOVER_MODE_CONFLICT


def is_batch4_connectors_enabled(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True iff Everflow Batch 4 split connectors are active (``b4_forwarding`` or ``b4_discord_only``)."""
    state = resolve_connector_cutover_state(profile=profile, environ=environ)
    return state in (ConnectorCutoverState.B4_FORWARDING, ConnectorCutoverState.B4_DISCORD_ONLY)


def resolve_bridge_mcp_mode(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Return effective legacy bridge MCP mode: ``full``, ``forward_migrated``, ``discord_only``, ``none``, or ``conflict``."""
    state = resolve_connector_cutover_state(profile=profile, environ=environ)
    if state is ConnectorCutoverState.B3B_STEADY:
        return "full"
    if state is ConnectorCutoverState.B4_FORWARDING:
        return "forward_migrated"
    if state is ConnectorCutoverState.B4_DISCORD_ONLY:
        return "discord_only"
    if state is ConnectorCutoverState.CORE_SPLIT_PUBLIC:
        return "none"
    return "conflict"


_EXTRA_PLUGIN_REGISTRATION_CONFLICTS: dict[Path, tuple[str, ...]] = {}


def _canonical_extra_plugin_dir(plugin_dir: Path | str) -> Path:
    path = Path(plugin_dir).expanduser()
    try:
        return path.resolve()
    except OSError:
        return path


def mark_extra_plugin_registration_conflict(
    plugin_dir: Path | str,
    conflicts: Iterable[str] = (),
) -> None:
    """Record an extra plugin rejected during research-host connector registration."""
    _EXTRA_PLUGIN_REGISTRATION_CONFLICTS[_canonical_extra_plugin_dir(plugin_dir)] = tuple(
        str(item) for item in conflicts if str(item)
    )


def clear_extra_plugin_registration_conflicts(
    plugin_dirs: Iterable[Path | str] | None = None,
) -> None:
    """Clear recorded research-host registration conflicts for ``plugin_dirs`` (or all if ``None``)."""
    if plugin_dirs is None:
        _EXTRA_PLUGIN_REGISTRATION_CONFLICTS.clear()
        return
    for plugin_dir in plugin_dirs:
        _EXTRA_PLUGIN_REGISTRATION_CONFLICTS.pop(_canonical_extra_plugin_dir(plugin_dir), None)


def is_extra_plugin_registration_conflicted(spec: Any) -> bool:
    """Return True if ``spec`` was rejected during research-host connector registration."""
    plugin_dir = getattr(spec, "plugin_dir", None)
    if plugin_dir is None:
        return False
    return _canonical_extra_plugin_dir(plugin_dir) in _EXTRA_PLUGIN_REGISTRATION_CONFLICTS


def is_extra_plugin_enabled(
    spec: Any,
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Evaluate whether an extra plugin declaring ``extensions['ai.dalton']`` is enabled.

    - Core profile always defaults disabled; deployers must explicitly set ``enabled_env``.
    - Everflow profile follows ``everflow_default`` unless overridden by ``enabled_env``.
    - Plugins declaring ``research_connector`` must provide a ``connector.py`` entry point
      and must not collide with built-in research-host routes.
    """
    env = os.environ if environ is None else environ
    if "DALTON_ENABLED" in env:
        dalton_on = parse_env_bool(env["DALTON_ENABLED"])
    else:
        try:
            from src.dalton.settings import is_dalton_enabled

            dalton_on = is_dalton_enabled()
        except ImportError:
            dalton_on = True
    if not dalton_on:
        return False

    if getattr(spec, "server_name_conflict", False):
        return False

    if is_extra_plugin_registration_conflicted(spec):
        return False

    rc = getattr(spec, "research_connector", None)
    if rc is not None:
        if rc.route_id in BUILTIN_RESEARCH_HOST_CONNECTOR_ROUTES or rc.route_id in BATCH4_HOST_CONNECTOR_ROUTES:
            return False
        if rc.entrypoint is None or not rc.entrypoint.is_file():
            return False
        if rc.server_name:
            from src.dalton.plugin_loader import (
                agent_config_mcp_server_names,
                builtin_bundled_mcp_server_names,
            )

            if (
                rc.server_name in MCP_SERVER_CAPABILITY_MAP
                or rc.server_name in builtin_bundled_mcp_server_names()
                or rc.server_name in agent_config_mcp_server_names(environ)
            ):
                return False

    if spec.connector_tier == "research_host":
        cutover_state = resolve_connector_cutover_state(profile=profile, environ=environ)
        if cutover_state is ConnectorCutoverState.CUTOVER_MODE_CONFLICT:
            return False
        if not is_batch3_connectors_enabled(profile=profile, environ=environ):
            return False

    if spec.enabled_env:
        raw_override = env.get(spec.enabled_env)
        if raw_override is not None and raw_override.strip():
            cleaned = raw_override.strip().lower()
            if parse_env_bool(cleaned):
                return True
            if cleaned in _FALSY_VALUES:
                return False
            logger.warning(
                "Unrecognized boolean value for %s; treating plugin %r as disabled (fail-closed).",
                spec.enabled_env,
                spec.plugin_name,
            )
            return False

    active_profile = (
        resolve_profile(
            app_env=env.get("APP_ENV", "") if environ is not None else None,
            dalton_profile=env.get("DALTON_PROFILE", "") if environ is not None else None,
        )
        if profile is None
        else profile
    )
    if active_profile is DeploymentProfile.CORE:
        return False
    return bool(spec.everflow_default)


def enabled_extra_plugin_dalton_specs(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[Any, ...]:
    """Return all currently enabled extra plugins declaring ``extensions['ai.dalton']``."""
    from src.dalton.plugin_loader import load_extra_plugin_dalton_specs

    specs = load_extra_plugin_dalton_specs(environ)
    if not specs:
        return ()
    return tuple(
        spec
        for spec in specs
        if is_extra_plugin_enabled(spec, profile=profile, environ=environ)
    )


def extra_trusted_provenance_servers(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> frozenset[str]:
    """Return trusted provenance MCP server names owned by enabled extra plugins."""
    from src.dalton.plugin_loader import (
        agent_config_mcp_server_names,
        builtin_bundled_mcp_server_names,
    )

    claimed: set[str] = (
        set(MCP_SERVER_CAPABILITY_MAP.keys())
        | set(builtin_bundled_mcp_server_names())
        | set(agent_config_mcp_server_names(environ))
    )
    servers: set[str] = set()
    for spec in enabled_extra_plugin_dalton_specs(profile=profile, environ=environ):
        owned: set[str] = set(spec.mcp_servers)
        for srv in spec.trusted_provenance_servers:
            if srv not in owned:
                logger.warning(
                    "Extra plugin %r declared trusted_provenance_servers entry %r not owned by the plugin; ignoring.",
                    spec.plugin_name,
                    srv,
                )
                continue
            if srv in claimed:
                logger.warning(
                    "Extra plugin %r declared trusted_provenance_servers entry %r already claimed by a built-in, agent_config, or earlier plugin; ignoring.",
                    spec.plugin_name,
                    srv,
                )
                continue
            servers.add(srv)
        claimed.update(owned)
    return frozenset(servers)


def extra_internal_library_servers(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Return MCP server names for enabled extra plugins with ``research_connector.role == 'internal_library'``."""
    out: list[str] = []
    seen: set[str] = set()
    for spec in enabled_extra_plugin_dalton_specs(profile=profile, environ=environ):
        rc = spec.research_connector
        if rc is not None and rc.role == "internal_library" and rc.server_name:
            if rc.server_name not in seen:
                seen.add(rc.server_name)
                out.append(rc.server_name)
    return tuple(out)


def extra_research_connector_specs(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[Any, ...]:
    """Return enabled extra plugin specs that declare a ``research_connector`` block."""
    return tuple(
        spec
        for spec in enabled_extra_plugin_dalton_specs(profile=profile, environ=environ)
        if spec.research_connector is not None
    )


def extra_all_research_connector_specs(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[Any, ...]:
    """Return enabled extra research-connector specs that opt into ``all`` / default fanout."""
    return tuple(
        spec
        for spec in extra_research_connector_specs(profile=profile, environ=environ)
        if spec.data_map is not None and spec.data_map.include_in_all
    )


def extra_data_map_specs(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[Any, ...]:
    """Return enabled extra plugin specs that declare a ``data_map`` block."""
    reserved = (
        BUILTIN_RESEARCH_HOST_CONNECTOR_ROUTES
        | BATCH4_HOST_CONNECTOR_ROUTES
        | frozenset(BRIDGE_ROUTE_CAPABILITY_MAP.keys())
    )
    return tuple(
        spec
        for spec in enabled_extra_plugin_dalton_specs(profile=profile, environ=environ)
        if spec.data_map is not None and spec.data_map.id not in reserved
    )


def extra_image_source_ids(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> frozenset[str]:
    """Return image source IDs declared by enabled extra plugins with ``image_source: true``."""
    reserved = (
        BUILTIN_RESEARCH_HOST_CONNECTOR_ROUTES
        | BATCH4_HOST_CONNECTOR_ROUTES
        | frozenset(BRIDGE_ROUTE_CAPABILITY_MAP.keys())
    )
    ids: set[str] = set()
    for spec in enabled_extra_plugin_dalton_specs(profile=profile, environ=environ):
        rc = spec.research_connector
        if rc is not None and rc.image_source and rc.route_id:
            ids.add(rc.route_id)
        elif getattr(spec, "image_source", False):
            src_id = str(getattr(spec, "image_source_id", "") or "").strip().lower()
            if src_id and src_id not in reserved:
                ids.add(src_id)
    return frozenset(ids)


def is_research_host_connector_enabled_by_cutover(
    connector_id: str | None,
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True iff a research-host ``/mcp/<connector_id>`` route is allowed under the cutover state.

    Shared by host connector registration, runtime request admission, and tests:
    - ``cutover_mode_conflict``: fail-closed (False for ALL old and new connectors).
    - Batch 4 connectors (``BATCH4_HOST_CONNECTOR_ROUTES``): enabled ONLY in
      ``b4_forwarding`` / ``b4_discord_only`` (never in ``b3b_steady`` or ``core_split_public``).
    - Built-in Batch 3b / Core connectors (``BUILTIN_RESEARCH_HOST_CONNECTOR_ROUTES``):
      enabled in all valid non-conflict states and never overridden by extra plugins.
    - Extra plugins: normalized lowercase lookup; fail-closed when no matching enabled
      ``research_host`` plugin declaration exists.
    """
    cleaned = str(connector_id or "").strip().lower()
    if not cleaned:
        return False
    state = resolve_connector_cutover_state(profile=profile, environ=environ)
    if state is ConnectorCutoverState.CUTOVER_MODE_CONFLICT:
        return False
    if cleaned in BATCH4_HOST_CONNECTOR_ROUTES:
        return state in (
            ConnectorCutoverState.B4_FORWARDING,
            ConnectorCutoverState.B4_DISCORD_ONLY,
        )
    if cleaned in BUILTIN_RESEARCH_HOST_CONNECTOR_ROUTES:
        return True
    from src.dalton.plugin_loader import find_extra_plugin_by_route_id

    extra_spec = find_extra_plugin_by_route_id(cleaned, environ=environ)
    if (
        extra_spec is not None
        and extra_spec.connector_tier == "research_host"
        and extra_spec.research_connector is not None
        and extra_spec.research_connector.route_id == cleaned
    ):
        return is_extra_plugin_enabled(extra_spec, profile=profile, environ=environ)
    return False


def is_research_host_internal_route_enabled_by_cutover(
    subpath: str | None,
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True iff a research-host ``/internal/<subpath>`` route is allowed under the cutover state."""
    cleaned = str(subpath or "").strip().lstrip("/").lower()
    if not cleaned:
        return False
    state = resolve_connector_cutover_state(profile=profile, environ=environ)
    if state is ConnectorCutoverState.CUTOVER_MODE_CONFLICT:
        return False
    if cleaned in BATCH4_HOST_INTERNAL_ROUTES:
        return state in (
            ConnectorCutoverState.B4_FORWARDING,
            ConnectorCutoverState.B4_DISCORD_ONLY,
        )
    return True


def is_discord_history_connector_url_valid(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True iff the effective ``DALTON_DISCORD_HISTORY_MCP_URL`` is a valid HTTP(S) URL."""
    from src.dalton.settings import get_dalton_discord_history_mcp_url, is_valid_http_url

    url = get_dalton_discord_history_mcp_url(profile=profile, environ=environ)
    return is_valid_http_url(url)


def is_batch3_connectors_enabled(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True when Batch 3 split MCP connectors should be mounted.

    - ``DeploymentProfile.CORE``: always True (Core ships and uses the split
      public connectors by default, subject to each connector's capability).
    - ``DeploymentProfile.EVERFLOW``: False by default so pre-cutover Everflow
      keeps legacy ``researchdata`` as the sole authoritative handler; becomes
      True once ``DALTON_RESEARCH_HOST_URL`` (or ``DALTON_RESEARCH_HOST_BASE_URL``)
      is explicitly set in ``.env`` by ``switch_research_host.sh --switch``.
    """
    env = os.environ if environ is None else environ
    active_profile = (
        resolve_profile(
            app_env=env.get("APP_ENV", "") if environ is not None else None,
            dalton_profile=env.get("DALTON_PROFILE", "") if environ is not None else None,
        )
        if profile is None
        else profile
    )
    if active_profile is DeploymentProfile.CORE:
        return True
    try:
        from src.dalton.settings import has_explicit_research_host_url

        return has_explicit_research_host_url(env)
    except ImportError:
        return bool(
            str(env.get("DALTON_RESEARCH_HOST_URL") or env.get("DALTON_RESEARCH_HOST_BASE_URL") or "").strip()
        )


def is_mcp_server_enabled_by_capability(
    server_name: str | None,
    *,
    capabilities: frozenset[CapabilityId] | None = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True iff the named MCP server is active under profile cutover and capabilities."""
    cleaned = str(server_name or "").strip()
    if not cleaned:
        return True
    cutover_state = resolve_connector_cutover_state(profile=profile, environ=environ)
    if cutover_state is ConnectorCutoverState.CUTOVER_MODE_CONFLICT and (
        cleaned == "researchdata"
        or cleaned in BATCH3_CONNECTOR_MCP_SERVERS
        or cleaned in BATCH4_CONNECTOR_MCP_SERVERS
    ):
        return False
    if cleaned == "researchdata":
        if cutover_state in (
            ConnectorCutoverState.B4_FORWARDING,
            ConnectorCutoverState.B4_DISCORD_ONLY,
            ConnectorCutoverState.CUTOVER_MODE_CONFLICT,
        ):
            return False
    if cleaned in BATCH3_CONNECTOR_MCP_SERVERS and not is_batch3_connectors_enabled(
        profile=profile, environ=environ
    ):
        return False
    if cleaned == "dalton_discord_history":
        if not is_discord_history_connector_url_valid(profile=profile, environ=environ):
            return False
    elif cleaned in BATCH4_COMMERCIAL_MCP_SERVERS:
        if cutover_state not in (
            ConnectorCutoverState.B4_FORWARDING,
            ConnectorCutoverState.B4_DISCORD_ONLY,
        ):
            return False
    if cleaned not in MCP_SERVER_CAPABILITY_MAP:
        from src.dalton.plugin_loader import find_extra_plugin_by_mcp_server

        extra_spec = find_extra_plugin_by_mcp_server(cleaned, environ=environ)
        if extra_spec is not None:
            return is_extra_plugin_enabled(extra_spec, profile=profile, environ=environ)
        return True
    req = MCP_SERVER_CAPABILITY_MAP.get(cleaned)
    if req is None:
        return True
    active = (
        effective_capabilities(profile=profile, environ=environ)
        if capabilities is None
        else capabilities
    )
    if is_capability_requirement_satisfied(req, active):
        return True
    if cleaned == "dalton_research_all":
        return bool(extra_research_connector_specs(profile=profile, environ=environ))
    return False


def is_upstream_research_skills_enabled(
    *,
    capabilities: frozenset[CapabilityId] | None = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True when the upstream ``langalpha-research`` bundle (and upstream ``onboarding``) is active.

    - Pure upstream OSS (``DALTON_ENABLED=false``): always True so upstream defaults stay intact
      regardless of whether the caller passes ``capabilities=effective_capabilities()`` or ``None``.
    - Standalone Core (``DALTON_PROFILE=core``): defaults True.
    - Everflow (``DALTON_PROFILE=everflow``): defaults False (overridable via ``DALTON_CAP_UPSTREAM_RESEARCH_SKILLS``).
    """
    from src.dalton.settings import is_dalton_enabled

    if environ is not None and "DALTON_ENABLED" in environ:
        if not parse_env_bool(environ["DALTON_ENABLED"]):
            return True
    elif not is_dalton_enabled():
        return True
    if capabilities is not None:
        return CapabilityId.UPSTREAM_RESEARCH_SKILLS in capabilities
    active = effective_capabilities(profile=profile, environ=environ)
    return CapabilityId.UPSTREAM_RESEARCH_SKILLS in active


def is_bundled_plugin_enabled_by_capability(
    bundle_name: str | None,
    *,
    capabilities: frozenset[CapabilityId] | None = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True iff the named bundled plugin is active under profile cutover and capabilities.

    Accepts both manifest names (``dalton-data``) and directory names
    (``dalton_data``) so raw directory reads and API lookups always agree.
    """
    cleaned = str(bundle_name or "").strip()
    if not cleaned:
        return True
    normalized = cleaned.replace("_", "-") if "_" in cleaned else cleaned
    cutover_state = resolve_connector_cutover_state(profile=profile, environ=environ)
    if cutover_state is ConnectorCutoverState.CUTOVER_MODE_CONFLICT and (
        normalized == "dalton-data"
        or normalized in BATCH3_CONNECTOR_BUNDLED_PLUGINS
        or normalized in BATCH4_CONNECTOR_BUNDLED_PLUGINS
    ):
        return False
    if normalized == "dalton-data":
        if cutover_state in (
            ConnectorCutoverState.B4_FORWARDING,
            ConnectorCutoverState.B4_DISCORD_ONLY,
            ConnectorCutoverState.CUTOVER_MODE_CONFLICT,
        ):
            return False
    if normalized in BATCH3_CONNECTOR_BUNDLED_PLUGINS and not is_batch3_connectors_enabled(
        profile=profile, environ=environ
    ):
        return False
    if normalized == "dalton-discord-history":
        if not is_discord_history_connector_url_valid(profile=profile, environ=environ):
            return False
    elif normalized in BATCH4_COMMERCIAL_BUNDLED_PLUGINS:
        if cutover_state not in (
            ConnectorCutoverState.B4_FORWARDING,
            ConnectorCutoverState.B4_DISCORD_ONLY,
        ):
            return False
    in_map = cleaned in BUNDLED_PLUGIN_CAPABILITY_MAP or (
        "_" in cleaned and normalized in BUNDLED_PLUGIN_CAPABILITY_MAP
    )
    if not in_map:
        from src.dalton.plugin_loader import find_extra_plugin_by_bundle_name

        extra_spec = find_extra_plugin_by_bundle_name(cleaned, environ=environ)
        if extra_spec is not None:
            return is_extra_plugin_enabled(extra_spec, profile=profile, environ=environ)
        return True
    req = BUNDLED_PLUGIN_CAPABILITY_MAP.get(cleaned)
    if req is None and "_" in cleaned:
        req = BUNDLED_PLUGIN_CAPABILITY_MAP.get(normalized)
    if req is None:
        return True
    if req is CapabilityId.UPSTREAM_RESEARCH_SKILLS:
        return is_upstream_research_skills_enabled(
            capabilities=capabilities,
            profile=profile,
            environ=environ,
        )
    active = (
        effective_capabilities(profile=profile, environ=environ)
        if capabilities is None
        else capabilities
    )
    if is_capability_requirement_satisfied(req, active):
        return True
    if normalized == "dalton-research-all":
        return bool(extra_research_connector_specs(profile=profile, environ=environ))
    return False


def filter_mcp_servers_by_capability(
    servers: Iterable[_ServerT],
    *,
    capabilities: frozenset[CapabilityId] | None = None,
) -> list[_ServerT]:
    """Filter MCPServerConfig objects to those whose required capability is enabled."""
    active = effective_capabilities() if capabilities is None else capabilities
    return [
        srv
        for srv in servers
        if is_mcp_server_enabled_by_capability(getattr(srv, "name", None), capabilities=active)
    ]


def filter_mcp_server_dicts_by_capability(
    servers: Iterable[Mapping[str, Any]] | None,
    *,
    capabilities: frozenset[CapabilityId] | None = None,
) -> list[Mapping[str, Any]]:
    """Filter raw YAML ``mcp.servers`` entries before merge/validation."""
    if not servers:
        return []
    active = effective_capabilities() if capabilities is None else capabilities
    return [
        srv
        for srv in servers
        if not isinstance(srv, Mapping)
        or is_mcp_server_enabled_by_capability(srv.get("name"), capabilities=active)
    ]


def filter_reconnectable_builtin_mcp(failed_servers: Iterable[str] | None) -> set[str]:
    """Filter ``failed_builtin_remote`` server names to those whose capability is enabled.

    Used by ``src/server/app/setup.py`` (`DALTON-HOOK(standalone-core)`) so a
    disabled server such as ``researchdata`` never triggers the background
    ``mcp-builtin-reconnect`` loop in Standalone Core deployments. Preserves
    the original server name string so exact matching against ``MCPConfig.servers``
    stays identical to upstream for names with leading/trailing whitespace.
    """
    if not failed_servers:
        return set()
    active = effective_capabilities()
    eligible: set[str] = set()
    for name in failed_servers:
        if not isinstance(name, str) or not name:
            continue
        if is_mcp_server_enabled_by_capability(name.strip(), capabilities=active):
            eligible.add(name)
    return eligible


def filter_reconnect_targets(
    failed_servers: Iterable[str] | None,
    requested: Collection[str] | None = None,
) -> set[str]:
    """Select failed built-in remote servers eligible for background reconnect.

    Applies capability filtering first and, when ``requested`` is provided,
    intersects with ``requested`` so ``reconnect_builtin_remote`` only spawns
    reconnect tasks for enabled servers.
    """
    eligible = filter_reconnectable_builtin_mcp(failed_servers)
    if requested is None:
        return eligible
    allowed = {name for name in requested if isinstance(name, str) and name}
    return eligible & allowed


def start_mcp_builtin_reconnect_task(
    log: logging.Logger | None = None,
) -> asyncio.Task[None] | None:
    """Start the background ``mcp-builtin-reconnect`` task only for enabled failed servers.

    Called from ``src/server/app/setup.py`` via a single ``DALTON-HOOK(standalone-core)``
    delegation line so startup gating, filtered target hand-off, and logging live in Dalton.
    """
    from harness.core.mcp_registry import get_global_registry, reconnect_builtin_remote

    booted_registry = get_global_registry()
    if booted_registry is None:
        return None
    failed_builtin = filter_reconnectable_builtin_mcp(booted_registry.failed_builtin_remote)
    if not failed_builtin:
        return None
    task = asyncio.create_task(
        reconnect_builtin_remote(frozenset(failed_builtin)),
        name="mcp-builtin-reconnect",
    )
    (log or logger).info(
        "Reconnecting built-in MCP servers in the background: %s",
        ", ".join(sorted(failed_builtin)),
    )
    return task


BRIDGE_ROUTE_CAPABILITY_MAP: Mapping[str, CapabilityRequirement] = MappingProxyType(
    {
        "all": INTERNAL_RESEARCH_CAPABILITIES,
        "alphaengine": CapabilityId.ALPHAENGINE,
        "transcript": CapabilityId.ALPHAENGINE,
        "guidepoint": CapabilityId.GUIDEPOINT,
        "company-wiki": CapabilityId.COMPANY_WIKI,
        "sales-notes": CapabilityId.SALES_NOTES,
        "sales-mail": (CapabilityId.SALES_NOTES, CapabilityId.TMTB),
        "tmtb": CapabilityId.TMTB,
        "funda-ai": CapabilityId.FUNDA_AI,
        "tmeet": CapabilityId.FUND_AUTOMATIONS,
        "gcal": CapabilityId.FUND_AUTOMATIONS,
        "discord-history": CapabilityId.CHANNEL_DISCORD,
        "estimates": CapabilityId.ESTIMATES,
        "cn-hk": CapabilityId.CN_HK,
        "market-regime": CapabilityId.DATA_JOBS,
        "xueqiu": CapabilityId.COMMUNITY_SOURCES,
        "employee": CapabilityId.COMMUNITY_SOURCES,
        "last30days": CapabilityId.COMMUNITY_SOURCES,
        "x-timeline": CapabilityId.COMMUNITY_SOURCES,
        "sec": CORE_CAPABILITY,
        "fred": CORE_CAPABILITY,
        "treasury": CORE_CAPABILITY,
    }
)

# Routes that exist ONLY on `dalton-research-host` (never served by the legacy
# `researchdata` bridge); inactive whenever research-host connectors are disabled.
RESEARCH_HOST_ONLY_ROUTE_CAPABILITY_MAP: Mapping[str, CapabilityRequirement] = MappingProxyType(
    {
        "bbg": CapabilityId.BBG,
    }
)


def is_research_source_enabled(
    source_id: str,
    *,
    capabilities: frozenset[CapabilityId] | None = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True iff the given research connector/source capability is enabled (independent of legacy bridge)."""
    active = effective_capabilities(profile=profile, environ=environ) if capabilities is None else capabilities
    cleaned = str(source_id or "").strip().lower()
    if cleaned in RESEARCH_HOST_ONLY_ROUTE_CAPABILITY_MAP:
        if not is_batch3_connectors_enabled():
            return False
        return is_capability_requirement_satisfied(
            RESEARCH_HOST_ONLY_ROUTE_CAPABILITY_MAP[cleaned], active
        )
    if cleaned not in BRIDGE_ROUTE_CAPABILITY_MAP:
        from src.dalton.plugin_loader import find_extra_plugin_by_route_id

        extra_spec = find_extra_plugin_by_route_id(cleaned, environ=environ)
        if extra_spec is not None:
            return is_extra_plugin_enabled(extra_spec, profile=profile, environ=environ)
        return False
    if is_capability_requirement_satisfied(BRIDGE_ROUTE_CAPABILITY_MAP[cleaned], active):
        return True
    if cleaned == "all":
        return bool(extra_all_research_connector_specs(profile=profile, environ=environ))
    return False


def is_bridge_route_enabled(
    route_id: str,
    *,
    capabilities: frozenset[CapabilityId] | None = None,
) -> bool:
    """Return True iff ``researchdata_bridge`` and the route's own capability are enabled."""
    cleaned = str(route_id or "").strip().lower()
    if cleaned in RESEARCH_HOST_ONLY_ROUTE_CAPABILITY_MAP:
        return False
    active = effective_capabilities() if capabilities is None else capabilities
    if CapabilityId.RESEARCHDATA_BRIDGE not in active:
        return False
    req = BRIDGE_ROUTE_CAPABILITY_MAP.get(cleaned)
    if req is not None:
        return is_capability_requirement_satisfied(req, active)
    if cleaned not in BRIDGE_ROUTE_CAPABILITY_MAP:
        from src.dalton.plugin_loader import find_extra_plugin_by_route_id

        extra_spec = find_extra_plugin_by_route_id(cleaned)
        if extra_spec is not None:
            return is_extra_plugin_enabled(extra_spec)
    return True


def is_bridge_route_migrated_to_connector(
    route_id: str | None,
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True iff legacy bridge MCP ``route_id`` has cut over to Batch 3 connectors (§6.4b (1) #3)."""
    cleaned = str(route_id or "").strip().lower()
    if cleaned not in BATCH3_CUTOVER_BRIDGE_ROUTES:
        return False
    return is_batch3_connectors_enabled(profile=profile, environ=environ)


def is_bridge_ingest_migrated_to_connector(
    target: str | None,
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True iff legacy bridge ingest endpoint ``target`` has cut over to ``research-host`` (§6.4b (1) #3)."""
    cleaned = str(target or "").strip().lower().strip("/")
    alias_map = {
        "wiki": "wiki",
        "wiki/ingest": "wiki",
        "company-wiki": "wiki",
        "company_wiki": "wiki",
        "sales-notes": "sales-notes",
        "sales_notes": "sales-notes",
        "sales-notes/ingest": "sales-notes",
    }
    normalized = alias_map.get(cleaned, cleaned)
    if normalized not in BATCH3_CUTOVER_INGEST_TARGETS:
        return False
    return is_batch3_connectors_enabled(profile=profile, environ=environ)


# ---------------------------------------------------------------------------
# Declarative registries for anti-leakage gate tests (§3.4 #1)
# ---------------------------------------------------------------------------

# Every background task (`asyncio.create_task`) and `.start()` background loop
# launched in `src/server/app/setup.py` must be classified here as either
# `CORE_CAPABILITY` (None) or a specific `CapabilityId`.
BACKGROUND_LOOP_REGISTRY: Mapping[str, CapabilityId | None] = MappingProxyType(
    {
        # Dalton lifespan tasks
        "dalton-startup-data-source-health": CORE_CAPABILITY,
        "dalton-transcription-reconcile": CapabilityId.TRANSCRIPTION,
        "dalton-data-task-scheduler": CapabilityId.DATA_JOBS,
        "dalton-chat-upload-cleanup": CORE_CAPABILITY,
        "dalton-team-model-catalog-follow": CORE_CAPABILITY,
        "dalton-startup-watchlist-reconcile": CORE_CAPABILITY,
        "dalton-personal-purge-resume": CORE_CAPABILITY,
        "dalton-integration-revoke-retry": CORE_CAPABILITY,
        "dalton-integration-health-sweep": CORE_CAPABILITY,
        "MemberRemovalWorker": CORE_CAPABILITY,
        # Filtered by filter_reconnectable_builtin_mcp (skips disabled servers like researchdata)
        "mcp-builtin-reconnect": CORE_CAPABILITY,
        # Upstream core platform background tasks & services
        "warm-brokerage-marks": CORE_CAPABILITY,
        "heap-settle": CORE_CAPABILITY,
        "PlatformSecretSweeper": CORE_CAPABILITY,
        "ToolsetSweeper": CORE_CAPABILITY,
        "HookOutboxDrainer": CORE_CAPABILITY,
        "RecoveryScanner": CORE_CAPABILITY,
        "restart_drain": CORE_CAPABILITY,
        "TurnCancelListener": CORE_CAPABILITY,
        "RedisBackgroundSingletons": CORE_CAPABILITY,
        "BrowserMemorySampler": CORE_CAPABILITY,
        "SandboxFeishuVaultScrubber": CORE_CAPABILITY,
        "MarketDataFeed": CORE_CAPABILITY,
        "AutomationScheduler": CORE_CAPABILITY,
        "PriceMonitorService": CORE_CAPABILITY,
        "WakeupSweeper": CORE_CAPABILITY,
        "IdleCompactionSweeper": CORE_CAPABILITY,
        "InsightService": CORE_CAPABILITY,
        "NewsRefreshService": CORE_CAPABILITY,
        "ProvenanceGCService": CORE_CAPABILITY,
        # Gated in setup.py by is_feature_enabled_system("drive") (default off in Everflow & Core)
        "DriveTrashSweep": CORE_CAPABILITY,
        "WorkspaceFileGCService": CORE_CAPABILITY,
        "SetupSettings": CORE_CAPABILITY,
        # Prod Audit 2 Batch 1: per-worker Redis diagnostics flush + PG leader sampler
        "RedisDiagnosticsService": CORE_CAPABILITY,
        # Durable failure-notice receipt sweeper (self-gates on is_failure_notice_enabled)
        "FailureNoticeSweeper": CORE_CAPABILITY,
    }
)

# Every route handler defined under `src/dalton/app/*.py` must be classified
# here as either `CORE_CAPABILITY` (None), a single `CapabilityId`, or a tuple
# of `CapabilityId` values (all required).
DALTON_ROUTE_CAPABILITY_REGISTRY: Mapping[
    tuple[str, str], CapabilityId | tuple[CapabilityId, ...] | None
] = MappingProxyType(
    {
        # --- public_og.py --- (share-preview OpenGraph fragment; brand-only fallback, no credentials)
        ("public_og.py", "get_public_og_meta"): CORE_CAPABILITY,
        # --- router.py ---
        ("router.py", "get_public_config_endpoint"): CORE_CAPABILITY,
        ("router.py", "get_capabilities_endpoint"): CORE_CAPABILITY,
        ("router.py", "update_company_automation_notify_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("router.py", "get_openclaw_health_endpoint"): CORE_CAPABILITY,
        ("router.py", "get_maintenance_admission_status_endpoint"): CORE_CAPABILITY,
        ("router.py", "probe_maintenance_admission_endpoint"): CORE_CAPABILITY,
        ("router.py", "get_browser_memory_diagnostics_endpoint"): CORE_CAPABILITY,
        ("router.py", "get_admin_redis_diagnostics_endpoint"): CORE_CAPABILITY,
        ("router.py", "get_native_models_status_endpoint"): CapabilityId.NATIVE_OAUTH_SYNC,
        ("router.py", "check_native_models_endpoint"): CapabilityId.NATIVE_OAUTH_SYNC,
        ("router.py", "sync_native_models_endpoint"): CapabilityId.NATIVE_OAUTH_SYNC,
        ("router.py", "retire_native_models_endpoint"): CapabilityId.NATIVE_OAUTH_SYNC,
        ("router.py", "restore_native_models_endpoint"): CapabilityId.NATIVE_OAUTH_SYNC,
        # Team Model Catalog (d051, CORE_CAPABILITY for both Everflow and Standalone Core)
        ("router.py", "get_team_models_catalog_endpoint"): CORE_CAPABILITY,
        ("router.py", "create_team_model_endpoint"): CORE_CAPABILITY,
        ("router.py", "create_team_provider_variant_endpoint"): CORE_CAPABILITY,
        ("router.py", "update_team_provider_variant_endpoint"): CORE_CAPABILITY,
        ("router.py", "update_team_curated_setup_endpoint"): CORE_CAPABILITY,
        ("router.py", "list_team_model_revisions_endpoint"): CORE_CAPABILITY,
        ("router.py", "get_team_model_revision_endpoint"): CORE_CAPABILITY,
        ("router.py", "rollback_team_models_endpoint"): CORE_CAPABILITY,
        ("router.py", "test_call_team_model_endpoint"): CORE_CAPABILITY,
        ("router.py", "resolve_team_legacy_import_endpoint"): CORE_CAPABILITY,
        ("router.py", "update_team_model_endpoint"): CORE_CAPABILITY,
        ("router.py", "set_team_model_visibility_endpoint"): CORE_CAPABILITY,
        ("router.py", "retire_team_model_endpoint"): CORE_CAPABILITY,
        ("router.py", "restore_team_model_endpoint"): CORE_CAPABILITY,
        ("router.py", "restore_team_model_default_endpoint"): CORE_CAPABILITY,
        ("router.py", "get_providers_status_endpoint"): CORE_CAPABILITY,
        ("router.py", "probe_provider_endpoint"): CORE_CAPABILITY,
        ("router.py", "get_available_models_endpoint"): CORE_CAPABILITY,
        ("router.py", "get_budget_endpoint"): CORE_CAPABILITY,
        ("router.py", "update_budget_endpoint"): CORE_CAPABILITY,
        ("router.py", "upsert_task_cap_endpoint"): CORE_CAPABILITY,
        ("router.py", "delete_task_cap_endpoint"): CORE_CAPABILITY,
        ("router.py", "get_budget_today_endpoint"): CORE_CAPABILITY,
        # Read-only sharing GET endpoints return 200 neutral payloads when colleague_sharing is off;
        # write endpoints (PUT) remain gated by CapabilityId.COLLEAGUE_SHARING (404 when off).
        ("router.py", "list_team_workspaces_endpoint"): CORE_CAPABILITY,
        ("router.py", "get_workspace_sharing_endpoint"): CORE_CAPABILITY,
        ("router.py", "update_workspace_sharing_endpoint"): CapabilityId.COLLEAGUE_SHARING,
        ("router.py", "get_workspace_settings_endpoint"): CORE_CAPABILITY,
        ("router.py", "update_workspace_settings_endpoint"): CORE_CAPABILITY,
        ("router.py", "get_user_sharing_settings_endpoint"): CORE_CAPABILITY,
        ("router.py", "update_user_sharing_settings_endpoint"): CapabilityId.COLLEAGUE_SHARING,
        ("router.py", "get_user_settings_endpoint"): CapabilityId.CONVERSATION_ARCHIVE,
        ("router.py", "update_user_settings_endpoint"): CapabilityId.CONVERSATION_ARCHIVE,
        ("router.py", "get_team_credentials_status_endpoint"): CORE_CAPABILITY,
        ("router.py", "list_knowledge_versions_endpoint"): CORE_CAPABILITY,
        ("router.py", "get_knowledge_version_endpoint"): CORE_CAPABILITY,
        ("router.py", "diff_knowledge_versions_endpoint"): CORE_CAPABILITY,
        ("router.py", "import_knowledge_document_endpoint"): CORE_CAPABILITY,
        ("router.py", "list_verdicts_endpoint"): CORE_CAPABILITY,
        ("router.py", "list_publications_endpoint"): CORE_CAPABILITY,
        ("router.py", "get_publication_endpoint"): CORE_CAPABILITY,
        ("router.py", "list_publish_requests_endpoint"): CORE_CAPABILITY,
        ("router.py", "put_dalton_automation_endpoint"): CORE_CAPABILITY,
        ("router.py", "get_coverage_board_endpoint"): CORE_CAPABILITY,
        ("router.py", "list_coverage_units_endpoint"): CORE_CAPABILITY,
        ("router.py", "get_coverage_unit_detail_endpoint"): CORE_CAPABILITY,
        ("router.py", "register_coverage_unit_endpoint"): CORE_CAPABILITY,
        ("router.py", "bind_coverage_unit_endpoint"): CORE_CAPABILITY,
        ("router.py", "unbind_coverage_unit_endpoint"): CORE_CAPABILITY,
        ("router.py", "archive_coverage_unit_endpoint"): CORE_CAPABILITY,
        ("router.py", "get_autonomy_report_endpoint"): CORE_CAPABILITY,
        ("router.py", "get_workspace_tracking_endpoint"): CORE_CAPABILITY,
        ("router.py", "update_workspace_tracking_endpoint"): CORE_CAPABILITY,
        # system-jobs endpoints are core for company/sector/home and gate ops/data internally
        ("router.py", "list_system_jobs_endpoint"): CORE_CAPABILITY,
        ("router.py", "toggle_system_job_endpoint"): CORE_CAPABILITY,
        ("router.py", "run_system_job_now_endpoint"): CORE_CAPABILITY,
        ("router.py", "rollback_system_job_endpoint"): CORE_CAPABILITY,
        ("router.py", "get_user_coverage_endpoint"): CORE_CAPABILITY,
        ("router.py", "mutate_user_coverage_endpoint"): CORE_CAPABILITY,
        ("router.py", "list_user_coverage_groups_endpoint"): CORE_CAPABILITY,
        ("router.py", "preview_user_coverage_group_endpoint"): CORE_CAPABILITY,
        ("router.py", "create_user_coverage_group_endpoint"): CORE_CAPABILITY,
        ("router.py", "delete_user_coverage_group_endpoint"): CORE_CAPABILITY,
        ("router.py", "resolve_user_coverage_group_endpoint"): CORE_CAPABILITY,
        ("router.py", "get_user_earnings_calendar_endpoint"): CORE_CAPABILITY,
        ("router.py", "put_user_earnings_calendar_mirror_endpoint"): CORE_CAPABILITY,
        ("router.py", "create_invite_endpoint"): CORE_CAPABILITY,
        ("router.py", "list_invites_endpoint"): CORE_CAPABILITY,
        ("router.py", "revoke_invite_endpoint"): CORE_CAPABILITY,
        ("router.py", "check_invite_endpoint"): CORE_CAPABILITY,
        ("router.py", "redeem_invite_endpoint"): CORE_CAPABILITY,
        ("router.py", "list_members_endpoint"): CORE_CAPABILITY,
        ("router.py", "update_member_tier_endpoint"): CORE_CAPABILITY,
        ("router.py", "remove_member_endpoint"): CORE_CAPABILITY,
        ("router.py", "restore_member_endpoint"): CORE_CAPABILITY,
        ("router.py", "list_feishu_read_scopes_endpoint"): CapabilityId.FEISHU_DOCS,
        ("router.py", "update_feishu_read_scopes_endpoint"): CapabilityId.FEISHU_DOCS,
        ("router.py", "list_feishu_spaces_endpoint"): CapabilityId.FEISHU_DOCS,
        ("router.py", "dalton_notify_feishu_bot_endpoint"): CapabilityId.CHANNEL_FEISHU,
        ("router.py", "dalton_notify_feishu_groups_endpoint"): CapabilityId.CHANNEL_FEISHU,
        ("router.py", "dalton_notify_discord_channel_verify_endpoint"): CapabilityId.CHANNEL_DISCORD,
        ("router.py", "dalton_notify_test_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("router.py", "get_ops_notify_targets_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("router.py", "put_ops_notify_targets_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("router.py", "get_underwriting_mandate_endpoint"): CORE_CAPABILITY,
        ("router.py", "put_underwriting_mandate_endpoint"): CORE_CAPABILITY,
        ("router.py", "put_member_mandate_endpoint"): CORE_CAPABILITY,
        ("router.py", "test_ops_notify_target_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("router.py", "report_delivery_precheck_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("router.py", "issue_report_delivery_confirmation_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("router.py", "global_search_endpoint"): CORE_CAPABILITY,
        # --- channels_router.py ---
        ("channels_router.py", "internal_gateway_lease_acquire_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_channel_runtime_credentials_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_gateway_lease_heartbeat_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_gateway_lease_release_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_inbound_register_and_resolve_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_bind_code_consume_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_session_command_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_state_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_settings_put_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_deliveries_authorize_and_claim_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_deliveries_preflight_send_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_deliveries_verify_dm_recipient_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_deliveries_progress_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_topics_lookup_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_attachments_upload_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_deliverables_download_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_snapshots_status_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_snapshots_download_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_thread_run_replay_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_inbound_progress_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_steers_reconcile_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_recover_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_action_tokens_mint_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_action_tokens_bind_card_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_action_tokens_inspect_gate_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_action_tokens_consume_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_interrupt_resumes_claim_text_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_interrupt_resumes_ack_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_interrupt_runtime_config_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_automation_runs_register_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_automation_runs_finishing_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_automation_runs_finish_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_weixin_accounts_reconcile_endpoint"): (
            CapabilityId.CHANNEL_GATEWAY,
            CapabilityId.CHANNEL_WEIXIN,
        ),
        ("channels_router.py", "internal_weixin_account_detail_endpoint"): (
            CapabilityId.CHANNEL_GATEWAY,
            CapabilityId.CHANNEL_WEIXIN,
        ),
        ("channels_router.py", "internal_weixin_account_cursor_endpoint"): (
            CapabilityId.CHANNEL_GATEWAY,
            CapabilityId.CHANNEL_WEIXIN,
        ),
        ("channels_router.py", "internal_weixin_account_status_endpoint"): (
            CapabilityId.CHANNEL_GATEWAY,
            CapabilityId.CHANNEL_WEIXIN,
        ),
        ("channels_router.py", "internal_weixin_login_session_get_endpoint"): (
            CapabilityId.CHANNEL_GATEWAY,
            CapabilityId.CHANNEL_WEIXIN,
        ),
        ("channels_router.py", "internal_weixin_login_session_patch_endpoint"): (
            CapabilityId.CHANNEL_GATEWAY,
            CapabilityId.CHANNEL_WEIXIN,
        ),
        ("channels_router.py", "internal_context_menu_prepare_endpoint"): (
            CapabilityId.CHANNEL_GATEWAY,
            CapabilityId.CHANNEL_DISCORD,
        ),
        ("channels_router.py", "internal_context_menu_consume_endpoint"): (
            CapabilityId.CHANNEL_GATEWAY,
            CapabilityId.CHANNEL_DISCORD,
        ),
        ("channels_router.py", "web_create_bind_code_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "web_get_bindings_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "web_put_channel_settings_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "web_mutate_discord_channel_endpoint"): (
            CapabilityId.CHANNEL_GATEWAY,
            CapabilityId.CHANNEL_DISCORD,
        ),
        ("channels_router.py", "web_delete_binding_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "web_weixin_qrcode_start_endpoint"): (
            CapabilityId.CHANNEL_GATEWAY,
            CapabilityId.CHANNEL_WEIXIN,
        ),
        ("channels_router.py", "web_weixin_qrcode_wait_endpoint"): (
            CapabilityId.CHANNEL_GATEWAY,
            CapabilityId.CHANNEL_WEIXIN,
        ),
        ("channels_router.py", "web_weixin_qrcode_verify_code_endpoint"): (
            CapabilityId.CHANNEL_GATEWAY,
            CapabilityId.CHANNEL_WEIXIN,
        ),
        ("channels_router.py", "web_weixin_admin_overview_endpoint"): (
            CapabilityId.CHANNEL_GATEWAY,
            CapabilityId.CHANNEL_WEIXIN,
        ),
        ("channels_router.py", "web_weixin_admin_config_put_endpoint"): (
            CapabilityId.CHANNEL_GATEWAY,
            CapabilityId.CHANNEL_WEIXIN,
        ),
        ("channels_router.py", "web_weixin_admin_delete_account_endpoint"): (
            CapabilityId.CHANNEL_GATEWAY,
            CapabilityId.CHANNEL_WEIXIN,
        ),
        ("channels_router.py", "web_weixin_admin_delete_user_weixin_endpoint"): (
            CapabilityId.CHANNEL_GATEWAY,
            CapabilityId.CHANNEL_WEIXIN,
        ),
        ("channels_router.py", "internal_failure_notice_plan_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        ("channels_router.py", "internal_ops_alert_targets_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        # --- automation_notifications_router.py ---
        ("automation_notifications_router.py", "internal_automation_notification_plan_endpoint"): CapabilityId.CHANNEL_GATEWAY,
        # --- data_task_notifications_router.py ---
        ("data_task_notifications_router.py", "internal_dedicated_feishu_vault_credentials_endpoint"): (
            CapabilityId.CHANNEL_GATEWAY,
            CapabilityId.CHANNEL_FEISHU,
        ),
        ("data_task_notifications_router.py", "internal_data_task_notification_plan_endpoint"): (
            CapabilityId.CHANNEL_GATEWAY,
            CapabilityId.DATA_JOBS,
        ),
        ("data_task_notifications_router.py", "internal_data_task_run_artifact_endpoint"): (
            CapabilityId.CHANNEL_GATEWAY,
            CapabilityId.DATA_JOBS,
        ),
        # --- transcriptions.py ---
        ("transcriptions.py", "internal_transcription_runtime_credentials_endpoint"): CapabilityId.TRANSCRIPTION,
        ("transcriptions.py", "create_or_submit_transcription_endpoint"): CapabilityId.TRANSCRIPTION,
        ("transcriptions.py", "get_transcription_usage_endpoint"): CapabilityId.TRANSCRIPTION,
        ("transcriptions.py", "start_transcription_upload_endpoint"): CapabilityId.TRANSCRIPTION,
        ("transcriptions.py", "sign_transcription_upload_part_endpoint"): CapabilityId.TRANSCRIPTION,
        ("transcriptions.py", "complete_transcription_upload_endpoint"): CapabilityId.TRANSCRIPTION,
        ("transcriptions.py", "abort_transcription_upload_endpoint"): CapabilityId.TRANSCRIPTION,
        ("transcriptions.py", "get_transcription_status_endpoint"): CapabilityId.TRANSCRIPTION,
        ("transcriptions.py", "get_transcription_result_endpoint"): CapabilityId.TRANSCRIPTION,
        ("transcriptions.py", "get_transcription_raw_result_endpoint"): CapabilityId.TRANSCRIPTION,
        ("transcriptions.py", "retry_transcription_endpoint"): CapabilityId.TRANSCRIPTION,
        ("transcriptions.py", "resubmit_transcription_endpoint"): CapabilityId.TRANSCRIPTION,
        ("transcriptions.py", "cancel_transcription_endpoint"): CapabilityId.TRANSCRIPTION,
        # --- oauth_native.py ---
        ("oauth_native.py", "muse_device_initiate"): CapabilityId.NATIVE_OAUTH_SYNC,
        ("oauth_native.py", "muse_device_poll"): CapabilityId.NATIVE_OAUTH_SYNC,
        ("oauth_native.py", "muse_status"): CapabilityId.NATIVE_OAUTH_SYNC,
        ("oauth_native.py", "muse_disconnect"): CapabilityId.NATIVE_OAUTH_SYNC,
        ("oauth_native.py", "antigravity_initiate"): CapabilityId.NATIVE_OAUTH_SYNC,
        ("oauth_native.py", "antigravity_poll"): CapabilityId.NATIVE_OAUTH_SYNC,
        ("oauth_native.py", "antigravity_callback"): CapabilityId.NATIVE_OAUTH_SYNC,
        ("oauth_native.py", "antigravity_status"): CapabilityId.NATIVE_OAUTH_SYNC,
        ("oauth_native.py", "antigravity_disconnect"): CapabilityId.NATIVE_OAUTH_SYNC,
        ("oauth_native.py", "xai_device_initiate"): CapabilityId.NATIVE_OAUTH_SYNC,
        ("oauth_native.py", "xai_device_poll"): CapabilityId.NATIVE_OAUTH_SYNC,
        ("oauth_native.py", "xai_status"): CapabilityId.NATIVE_OAUTH_SYNC,
        ("oauth_native.py", "xai_disconnect"): CapabilityId.NATIVE_OAUTH_SYNC,
        # --- internal_llm_router.py / internal_model_availability_router.py / internal_usage_router.py ---
        ("internal_llm_router.py", "internal_llm_complete"): CapabilityId.DATA_JOBS,
        ("internal_model_availability_router.py", "internal_model_availability_check"): CapabilityId.NATIVE_OAUTH_SYNC,
        ("internal_usage_router.py", "get_usage_by_model_endpoint"): CORE_CAPABILITY,
        # --- chat_uploads.py (core large-file multipart upload) ---
        ("chat_uploads.py", "create_chat_upload_endpoint"): CORE_CAPABILITY,
        ("chat_uploads.py", "upload_chat_part_endpoint"): CORE_CAPABILITY,
        ("chat_uploads.py", "complete_chat_upload_endpoint"): CORE_CAPABILITY,
        ("chat_uploads.py", "download_sandbox_chat_upload_endpoint"): CORE_CAPABILITY,
        ("workspace_file_download.py", "download_workspace_file_with_ticket"): CORE_CAPABILITY,  # one-time ticket from download-url
        ("chat_uploads.py", "get_chat_upload_endpoint"): CORE_CAPABILITY,
        ("chat_uploads.py", "cancel_chat_upload_endpoint"): CORE_CAPABILITY,
        # --- watchlist.py (Personal Watchlist three-tier, custom columns, view presets, export & outbox reconciler) ---
        ("watchlist.py", "get_watchlist_endpoint"): CORE_CAPABILITY,
        ("watchlist.py", "get_watchlist_metrics_endpoint"): CORE_CAPABILITY,
        ("watchlist.py", "list_watchlist_custom_columns_endpoint"): CORE_CAPABILITY,
        ("watchlist.py", "create_watchlist_custom_column_endpoint"): CORE_CAPABILITY,
        ("watchlist.py", "update_watchlist_custom_column_endpoint"): CORE_CAPABILITY,
        ("watchlist.py", "delete_watchlist_custom_column_endpoint"): CORE_CAPABILITY,
        ("watchlist.py", "list_watchlist_views_endpoint"): CORE_CAPABILITY,
        ("watchlist.py", "create_watchlist_view_endpoint"): CORE_CAPABILITY,
        ("watchlist.py", "update_watchlist_view_endpoint"): CORE_CAPABILITY,
        ("watchlist.py", "delete_watchlist_view_endpoint"): CORE_CAPABILITY,
        ("watchlist.py", "export_watchlist_csv_endpoint"): CORE_CAPABILITY,
        ("watchlist.py", "get_watchlist_tier_policies_endpoint"): CORE_CAPABILITY,
        ("watchlist.py", "preview_watchlist_tier_policy_endpoint"): CORE_CAPABILITY,
        ("watchlist.py", "update_watchlist_tier_policy_endpoint"): CORE_CAPABILITY,
        ("watchlist.py", "reset_watchlist_tier_policy_endpoint"): CORE_CAPABILITY,
        ("watchlist.py", "preview_watchlist_mutation_endpoint"): CORE_CAPABILITY,
        ("watchlist.py", "mutate_watchlist_endpoint"): CORE_CAPABILITY,
        ("watchlist.py", "reconcile_watchlist_endpoint"): CORE_CAPABILITY,
        # --- research_host/app.py (standalone research-host service) ---
        ("research_host/app.py", "healthz"): CORE_CAPABILITY,
        ("research_host/app.py", "admin_health"): CORE_CAPABILITY,
        ("research_host/app.py", "list_admin_sources"): CORE_CAPABILITY,
        ("research_host/app.py", "refresh_external_access_policy"): CORE_CAPABILITY,
        ("research_host/app.py", "get_drain"): CORE_CAPABILITY,
        ("research_host/app.py", "set_drain"): CORE_CAPABILITY,
        ("research_host/app.py", "acquire_connector_lock"): CORE_CAPABILITY,
        ("research_host/app.py", "get_connector_prepare_handoff"): CORE_CAPABILITY,
        ("research_host/app.py", "post_connector_prepare_handoff"): CORE_CAPABILITY,
        ("research_host/app.py", "get_wiki_pause_writes"): CapabilityId.COMPANY_WIKI,
        ("research_host/app.py", "set_wiki_pause_writes"): CapabilityId.COMPANY_WIKI,
        ("research_host/app.py", "mcp_endpoint"): INTERNAL_RESEARCH_CAPABILITIES,
        ("research_host/app.py", "ingest_endpoint"): (
            CapabilityId.COMPANY_WIKI,
            CapabilityId.SALES_NOTES,
        ),
        ("research_host/app.py", "internal_route_endpoint"): CORE_CAPABILITY,
        # --- deployment_credentials/router.py (shared Core & Everflow admin settings) ---
        ("deployment_credentials/router.py", "get_deployment_settings_endpoint"): CORE_CAPABILITY,
        ("deployment_credentials/router.py", "put_deployment_settings_endpoint"): CORE_CAPABILITY,
        ("deployment_credentials/router.py", "test_deployment_settings_endpoint"): CORE_CAPABILITY,
        ("deployment_credentials/router.py", "get_research_source_access_endpoint"): CORE_CAPABILITY,
        ("deployment_credentials/router.py", "put_research_source_access_endpoint"): CORE_CAPABILITY,
        # --- integrations_router.py (per-service single-capability gating in handlers, §6 item 1) ---
        ("integrations_router.py", "list_personal_integrations_endpoint"): CORE_CAPABILITY,
        ("integrations_router.py", "authorize_personal_integration_endpoint"): CORE_CAPABILITY,
        ("integrations_router.py", "oauth_callback_personal_integration_endpoint"): CORE_CAPABILITY,
        ("integrations_router.py", "confirm_personal_integration_endpoint"): CORE_CAPABILITY,
        ("integrations_router.py", "update_personal_integration_preferences_endpoint"): CORE_CAPABILITY,
        ("integrations_router.py", "list_personal_google_calendars_endpoint"): CapabilityId.GOOGLE_CALENDAR,
        ("integrations_router.py", "disconnect_personal_integration_service_endpoint"): CORE_CAPABILITY,
        ("integrations_router.py", "disconnect_personal_integration_provider_endpoint"): CORE_CAPABILITY,
        ("integrations_router.py", "retry_personal_integration_revoke_endpoint"): CORE_CAPABILITY,
        ("integrations_router.py", "feishu_integration_events_endpoint"): CORE_CAPABILITY,
        ("integrations_router.py", "feishu_integration_internal_events_endpoint"): CORE_CAPABILITY,
        # --- tracker_calendar_router.py (Everflow earnings tracker gate, §5.3, §6 item 2) ---
        ("tracker_calendar_router.py", "tracker_calendar_mcp_endpoint"): CapabilityId.FUND_AUTOMATIONS,
        # --- market_digest_mail_router.py (Everflow market-digest Feishu mail token exchange, §4.1(2)) ---
        ("market_digest_mail_router.py", "market_digest_mail_token_endpoint"): CapabilityId.FUND_AUTOMATIONS,
        # --- report_profiles_router.py (report profiles the exposed skills declare) ---
        ("report_profiles_router.py", "list_report_profiles"): CORE_CAPABILITY,
    }
)


def drive_disabled_reasons() -> tuple[str, ...]:
    """Return active Dalton switches that forbid enabling upstream Drive.

    Drive remains forced off in Dalton whenever either colleague workspace
    access (``is_dalton_sharing_auth_enabled`` / ``is_colleague_dispatch_enabled``)
    or per-computer CLI tokens (``computer_cli_tokens``) is enabled, until
    cross-user mount unmount-before-handoff, caller-propagated ``converge_soon``,
    and caller-bound CLI token Drive permissions land in a dedicated batch.
    """
    from src.dalton.settings import (
        is_colleague_dispatch_enabled,
        is_computer_cli_tokens_enabled,
        is_dalton_enabled,
        is_dalton_sharing_auth_enabled,
    )

    if not is_dalton_enabled():
        return ()
    reasons: list[str] = []
    if is_dalton_sharing_auth_enabled() or is_colleague_dispatch_enabled():
        reasons.append("colleague_sharing")
    if is_computer_cli_tokens_enabled():
        reasons.append("computer_cli_tokens")
    return tuple(reasons)


def is_drive_blocked_by_dalton(*, explicit_enable: bool = True) -> bool:
    """Return True when Dalton requires Drive to stay off.

    When ``explicit_enable`` is False (no explicit ``features.drive.enabled: true``
    override in infrastructure config), Drive stays off by default whenever Dalton
    is enabled (both Everflow and Core profiles). When ``explicit_enable`` is True,
    Drive is still forced off if any blocking Dalton switch is active.
    """
    from src.dalton.settings import is_dalton_enabled

    if not is_dalton_enabled():
        return False
    if not explicit_enable:
        return True
    return bool(drive_disabled_reasons())


def check_drive_startup_guard(log: logging.Logger) -> bool:
    """Log an error at startup if ``features.drive.enabled`` is refused by Dalton.

    Returns ``True`` when Drive was explicitly configured enabled and forced off
    by active colleague access or ``computer_cli_tokens``; returns ``False``
    otherwise.
    """
    from src.config import features as feature_catalog

    spec = feature_catalog.feature_catalog().get("drive")
    if spec is None:
        return False
    override = feature_catalog.get_infrastructure_config().features.get("drive")
    configured_enabled = override is not None and override.enabled is True
    if not configured_enabled:
        return False
    reasons = drive_disabled_reasons()
    if not reasons:
        return False
    log.error(
        "Refusing to enable Drive (features.drive.enabled=true) while Dalton %s "
        "is enabled; forcing Drive off across all routes, mounts, and background "
        "tasks until cross-user unmount-before-handoff, caller-propagated "
        "converge_soon, and caller-bound CLI token Drive permissions are completed.",
        ", ".join(reasons),
    )
    return True
