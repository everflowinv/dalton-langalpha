"""Dalton behavioral configuration and environment accessors.

Centralizes all environment variable and YAML config reads for Dalton modules
so service/handler modules never call ``os.getenv`` directly (per ``src/server/AGENTS.md``).
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import uuid
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from src.config.env import HOST_IP, LOCAL_DEV_USER_ID
from src.config.settings import HOST_MODE
from src.dalton.profile import (
    DeploymentProfile,
    FALSY_ENV_VALUES,
    parse_env_bool,
    resolve_profile,
)
from src.dalton.sec_identity import (
    DEFAULT_SEC_USER_AGENT as DEFAULT_SEC_USER_AGENT,
    resolve_sec_user_agent,
)

logger = logging.getLogger(__name__)

DALTON_YAML_PATH = Path(__file__).resolve().parent / "dalton.yaml"
DALTON_CORE_YAML_PATH = Path(__file__).resolve().parent / "dalton.core.yaml"
REPO_ROOT = Path(__file__).resolve().parents[2]


class DaltonModelsConfig(BaseModel):
    """Model provider switches and assist role defaults (P0N.1, P0N.8, L27)."""

    disabled_providers: list[str] = Field(default_factory=list)
    assist_model: str = ""
    assist_fallback_model: str | list[str] = Field(default_factory=list)
    probe_models: dict[str, str] = Field(default_factory=dict)


class DaltonWebSearchConfig(BaseModel):
    """Default models for direct x_search and Gemini grounding tools (read from ``dalton.yaml``)."""

    x_search_model: str = "grok-4.3"
    gemini_grounding_model: str = "gemini-3.5-flash-lite"

    @field_validator("x_search_model", mode="before")
    @classmethod
    def _default_x_search_model(cls, v: Any) -> str:
        text = str(v or "").strip()
        return text or str(cls.model_fields["x_search_model"].default)

    @field_validator("gemini_grounding_model", mode="before")
    @classmethod
    def _default_gemini_grounding_model(cls, v: Any) -> str:
        text = str(v or "").strip()
        return text or str(cls.model_fields["gemini_grounding_model"].default)


class DaltonInternalLLMConfig(BaseModel):
    """Host internal LLM endpoint allowlist (read from `dalton.yaml`)."""

    allowed_models: list[str] = Field(default_factory=list)


class DaltonBudgetDefaults(BaseModel):
    """Default parameters for LocalBudgetPort (P0.8)."""

    default_daily_cap_usd: float | None = None
    default_task_cap_usd: float | None = None
    unattended_cash_daily_cap_usd: float = Field(default=2.00, ge=0)
    company_unattended_cash_daily_cap_usd: float = Field(default=10.00, ge=0)
    reserve_chunk_usd: float = Field(default=1.00, gt=0)
    admission_floor_usd: float = Field(default=0.25, ge=0)
    lease_ttl_seconds: int = Field(default=300, ge=30)


class DaltonKnowledgeConfig(BaseModel):
    """Company knowledge layer settings (PK.1-PK.7)."""

    enabled: bool = True
    max_doc_bytes: int = Field(default=1_048_576, gt=0)


@lru_cache(maxsize=1)
def _yaml_mandate_defaults() -> dict[str, Any]:
    """The ``mandate:`` section of ``dalton.yaml``: the single default table for odds hurdles."""
    raw = yaml.safe_load(DALTON_YAML_PATH.read_text(encoding="utf-8")) or {}
    section = raw.get("mandate") if isinstance(raw, dict) else None
    return dict(section) if isinstance(section, dict) else {}


class DaltonMandateSettings(BaseModel):
    """Underwriting mandate hurdle and staleness parameters (§5, §12.1, §12.8, §12.9).

    Defaults live only in ``dalton.yaml`` (``mandate:``); keys missing from the
    input are filled from there. Team / external-member overrides are layered on
    top by :func:`src.dalton.mandate.get_effective_mandate`.
    """

    # Rates and distances are fractions (0-1, i.e. up to 100%); at the schema's
    # longest horizon (60 months) (1 + 1)^5 stays finite.
    long_hurdle_annual: float = Field(ge=0.0, le=1.0)
    short_hurdle_annual: float = Field(ge=0.0, le=1.0)
    min_total_return: float = Field(ge=0.0, le=1.0)
    max_adverse_move_act_now: float = Field(ge=0.0, le=1.0)
    max_entry_distance: float = Field(ge=0.0, le=1.0)
    call_hurdle_annual: float = Field(ge=0.0, le=1.0)
    anchor_stale_days: int = Field(ge=1, le=365)
    anchor_stale_move: float = Field(ge=0.0, le=1.0)

    @model_validator(mode="before")
    @classmethod
    def _coerce_legacy_and_fill_defaults(cls, data: Any) -> Any:
        if data is None:
            data = {}
        if not isinstance(data, dict):
            return data
        if "max_adverse_move_act_now" not in data:
            legacy = data.get("max_bear_loss_act_now")
            if legacy is not None:
                data = dict(data)
                data["max_adverse_move_act_now"] = abs(float(legacy))
        return {**_yaml_mandate_defaults(), **data}

    @property
    def max_bear_loss_act_now(self) -> float:
        """Signed compatibility alias for §5 (`-max_adverse_move_act_now`)."""
        return -self.max_adverse_move_act_now

    def snapshot_hurdles(self, horizon_months: int = 12) -> dict[str, float | int]:
        """Return the hurdle snapshot stored on `underwriting.hurdles` at write time (§12.9)."""
        snap: dict[str, float | int] = dict(self.model_dump())
        snap["horizon_months"] = int(horizon_months)
        return snap


class DaltonPublishConfig(BaseModel):
    """Publication governance settings (PK.8-PK.13, P0N.5)."""

    enabled: bool = True
    reviewer_models: list[str] = Field(default_factory=list)
    # Number audit (check_draft / publish): labelling and judging figures. Its own
    # models, not the shared assist slot. Named in dalton.yaml only; empty here so a
    # missing config fails loudly instead of quietly picking a model.
    audit_model: str = ""
    # Language review (check_language). Empty falls back to audit_model in
    # dalton_model_default, so one yaml key moves both unless split deliberately.
    language_model: str = ""
    audit_fallback_models: list[str] = Field(default_factory=list)
    audit_timeout_s: float = Field(default=300.0, gt=0)
    audit_concurrency: int = Field(default=8, ge=1, le=32)
    audit_judge_batch_size: int = Field(default=50, ge=1, le=100)
    # Wall-time budget for one whole audit (extraction, labelling, matching, judge), seconds.
    audit_total_timeout_s: float = Field(default=1800.0, gt=0)
    audit_prompt_version: str = "audit_v1"
    prompt_version: str = "audit_v1"
    approval_ttl_hours: int = Field(default=168, gt=0)
    max_file_bytes: int = Field(default=20_971_520, gt=0)


class DaltonAutonomyConfig(BaseModel):
    """Autonomous research agenda and preflight settings (PK.14-PK.20)."""

    enabled: bool = True
    # Probe-phase budget. A finished run then triages historical filings with a
    # fresh wait of this same length, so one preflight can take about twice
    # preflight_timeout_s.
    preflight_timeout_s: float = Field(default=45.0, gt=0)
    # Company-watch only. One reminder per consecutive-timeout cycle, checked
    # at the start of the next run. The cycle starts when the count goes from
    # 0 to 1. The streak resets only when every probe this run requested
    # actually succeeded. Backoff, a degraded or partial probe, an exhausted
    # budget, and any early return do not reset it.
    preflight_timeout_streak: int = Field(default=3, ge=1)
    data_health_timeout_s: float = Field(default=600.0, gt=0)
    unattended_cash_fallback_enabled: bool = False
    unattended_cash_fallback_models: list[str] = Field(default_factory=list)


class DaltonConversationsConfig(BaseModel):
    """Read-only conversation archive retrieval settings."""

    enabled: bool = True
    embedding_model: str = ""
    embedding_model_preferred: str = ""
    embedding_dimensions: int = Field(default=3072, gt=0)
    recency_half_life_days: float = Field(default=180.0, gt=0)
    recency_floor: float = Field(default=0.7, ge=0.0, le=1.0)


class DaltonCredentialsConfig(BaseModel):
    """Team credential sharing configuration (`credentials.sharing: team | "off"`)."""

    sharing: Literal["team", "off"] = "team"

    @field_validator("sharing", mode="before")
    @classmethod
    def _normalize_sharing(cls, v: Any) -> Any:
        if v is False:
            return "off"
        if v is True:
            return "team"
        if isinstance(v, str):
            lowered = v.strip().lower()
            if lowered in ("off", "false"):
                return "off"
            if lowered in ("team", "true", "on"):
                return "team"
        return v


class DaltonColleagueDispatchConfig(BaseModel):
    """Master feature flag for colleague workspace task dispatch & questioning (d020)."""

    enabled: bool = False


class DaltonComputerCliTokensConfig(BaseModel):
    """Master flag for #656's per-computer CLI tokens (`lac1.*`, what the ``la``
    CLI presents from inside a sandbox).

    Off (the default): no token file is written into a sandbox, no
    ``computer_cli_tokens`` row is minted, the sweep never claims or prunes,
    and a presented token authenticates nothing (401). Turning it from on to
    off also calls for the one-shot full-table revocation
    (``scripts/dalton/revoke_computer_cli_tokens.py``).
    """

    enabled: bool = False


class DaltonArtifactPublishingConfig(BaseModel):
    """Master flag for #666's artifact publishing, versions and file comments.

    Off (the code default; production sets it true — user decision 11-03):
    publishing and ``keep_updated`` answer 403, the comment write routes
    answer 403, a send carrying ``artifact_comment_ids`` is refused 409 before
    the stream starts, ``keep_updated_after_turn`` returns without cutting a
    version, and the agent's ``reply_to_comment`` tool is not registered
    (a deployment-level choice, so the tool list holds still within one
    deployment; flipping it is a deployment change that re-records the
    request lock). Old links keep working: reading, unsharing and the legacy
    first-read conversion stay open.
    """

    enabled: bool = False


class DaltonProblemReportsConfig(BaseModel):
    """Master flag for problem report submission & thumb-down forwarding.

    Off (the default): ``/api/v1/reports/config`` answers ``enabled=false``,
    ``POST /api/v1/reports`` answers 404, and thumb-down feedback stays local.
    """

    enabled: bool = False


class DaltonWidgetRenderConfig(BaseModel):
    """Master flag for #893's ShowWidget server-side headless Chromium render check.

    Off (the default in both Everflow and Core): ShowWidget skips the backend
    Chromium render/screenshot check while keeping frontend streaming and widget
    thread communication active.
    """

    enabled: bool = False


class DaltonCoverageUnitsConfig(BaseModel):
    """Coverage-unit identity registry switch (`dalton_coverage_units`, d023, sector layer P0).

    Off (the default): workspace coverage identity uses the compatible rules only
    (company knowledge doc → implicit company; Home; everything else unclassified)
    and the registry table is never read. On: a registered active unit bound to
    the workspace wins over the compatible rules.
    """

    enabled: bool = False


class DaltonDataJobsConfig(BaseModel):
    """Master switch and memory admission threshold for OC-1 deterministic data tasks (`d029`).

    Off (the default): the scheduler loop does not start and no task containers are created.
    """

    enabled: bool = False
    min_free_mem_mb: int = Field(default=1280, ge=0)


class DaltonChatUploadsConfig(BaseModel):
    """Server-side streaming deadlines and sweeper toggle for chat composer uploads (`d033`)."""

    part_read_idle_timeout_s: float = Field(default=30.0, gt=0)
    part_read_total_timeout_s: float = Field(default=180.0, gt=0)
    cleanup_enabled: bool = True


# A fake-IP exemption may never reach these, whatever the config says: they are
# the internal services and metadata endpoint the fetch guard exists to protect.
NEVER_EXEMPT_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = tuple(
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
    )
)


# IPv6 ranges that carry an IPv4 address inside them (mapped, compatible, NAT64,
# 6to4), with the bit offset of the embedded address. A range in one of them is
# checked as the IPv4 range it embeds, so ``::ffff:10.0.0.0/104`` cannot exempt 10/8.
_EMBEDDED_IPV4_PREFIXES: tuple[tuple[ipaddress.IPv6Network, int], ...] = (
    (ipaddress.IPv6Network("::ffff:0:0/96"), 0),
    (ipaddress.IPv6Network("::/96"), 0),
    (ipaddress.IPv6Network("64:ff9b::/96"), 0),
    (ipaddress.IPv6Network("2002::/16"), 80),
)


def embedded_ipv4_networks(net: ipaddress.IPv6Network) -> list[ipaddress.IPv4Network]:
    """The IPv4 ranges an IPv6 range can reach through embedded-IPv4 encodings."""
    found: list[ipaddress.IPv4Network] = []
    for prefix, shift in _EMBEDDED_IPV4_PREFIXES:
        if not net.overlaps(prefix):
            continue
        if net.prefixlen <= prefix.prefixlen:
            found.append(ipaddress.IPv4Network("0.0.0.0/0"))
            continue
        bits = min(net.prefixlen - prefix.prefixlen, 32)
        v4 = (int(net.network_address) >> shift) & 0xFFFFFFFF
        found.append(ipaddress.IPv4Network((v4, bits), strict=False))
    return found


def _protected_clash(
    net: ipaddress.IPv4Network | ipaddress.IPv6Network,
) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    candidates = [net]
    if net.version == 6:
        candidates.extend(embedded_ipv4_networks(net))
    for cand in candidates:
        for protected in NEVER_EXEMPT_NETWORKS:
            if protected.version == cand.version and cand.overlaps(protected):
                return protected
    return None


DEFAULT_FAKE_IP_REAL_RESOLVERS = ["https://1.1.1.1/dns-query", "https://dns.google/resolve"]


class DaltonNetworkConfig(BaseModel):
    """Network environment the backend container runs in."""

    fake_ip_cidrs: list[str] = Field(default_factory=list)
    # DNS-over-HTTPS JSON endpoints, tried in order, that give a fake-IP host's
    # real addresses: the proxy connects to those, so they are what the guard checks.
    fake_ip_real_resolver: list[str] = Field(
        default_factory=lambda: list(DEFAULT_FAKE_IP_REAL_RESOLVERS)
    )

    @field_validator("fake_ip_real_resolver", mode="before")
    @classmethod
    def _validate_resolvers(cls, v: Any) -> list[str]:
        if v is None:
            return []
        if isinstance(v, str):
            v = [v]
        kept: list[str] = []
        for raw in v:
            url = str(raw).strip()
            if url.startswith("https://"):
                kept.append(url)
            else:
                logger.error("network.fake_ip_real_resolver: dropping %r, not an https URL", raw)
        return kept

    @field_validator("fake_ip_cidrs", mode="before")
    @classmethod
    def _validate_fake_ip_cidrs(cls, v: Any) -> list[str]:
        # A bad entry is dropped, not raised: failing validation would take the
        # whole Dalton config down, and a dropped range only exempts nothing.
        if v is None:
            return []
        if isinstance(v, str):
            v = [v]
        normalized: list[str] = []
        for raw in v:
            try:
                net = ipaddress.ip_network(str(raw).strip(), strict=False)
            except ValueError:
                logger.error("network.fake_ip_cidrs: dropping %r, not a valid CIDR", raw)
                continue
            clash = _protected_clash(net)
            if clash is not None:
                logger.error(
                    "network.fake_ip_cidrs: dropping %s, it overlaps protected range %s "
                    "(internal or metadata addresses must stay blocked)",
                    net,
                    clash,
                )
                continue
            normalized.append(str(net))
        return normalized


class DaltonWeixinConfig(BaseModel):
    """Multi-account personal Weixin channel defaults (overridable via DB config / env)."""

    allow_external: bool = True
    max_concurrent_accounts: int = Field(default=200, ge=1, le=5000)


class DaltonConfig(BaseModel):
    """Root Dalton behavioral configuration loaded from ``src/dalton/dalton.yaml``."""

    enabled: bool = True
    pm_user_ids: list[str] = Field(default_factory=lambda: [LOCAL_DEV_USER_ID])
    timezone: str = "Asia/Shanghai"
    credentials: DaltonCredentialsConfig = Field(default_factory=DaltonCredentialsConfig)
    colleague_dispatch: DaltonColleagueDispatchConfig = Field(
        default_factory=DaltonColleagueDispatchConfig
    )
    computer_cli_tokens: DaltonComputerCliTokensConfig = Field(
        default_factory=DaltonComputerCliTokensConfig
    )
    artifact_publishing: DaltonArtifactPublishingConfig = Field(
        default_factory=DaltonArtifactPublishingConfig
    )
    problem_reports: DaltonProblemReportsConfig = Field(
        default_factory=DaltonProblemReportsConfig
    )
    widget_render: DaltonWidgetRenderConfig = Field(
        default_factory=DaltonWidgetRenderConfig
    )
    coverage_units: DaltonCoverageUnitsConfig = Field(
        default_factory=DaltonCoverageUnitsConfig
    )
    data_jobs: DaltonDataJobsConfig = Field(
        default_factory=DaltonDataJobsConfig
    )
    chat_uploads: DaltonChatUploadsConfig = Field(
        default_factory=DaltonChatUploadsConfig
    )
    models: DaltonModelsConfig = Field(default_factory=DaltonModelsConfig)
    web_search: DaltonWebSearchConfig = Field(default_factory=DaltonWebSearchConfig)
    internal_llm: DaltonInternalLLMConfig = Field(default_factory=DaltonInternalLLMConfig)
    budget: DaltonBudgetDefaults = Field(default_factory=DaltonBudgetDefaults)
    knowledge: DaltonKnowledgeConfig = Field(default_factory=DaltonKnowledgeConfig)
    mandate: DaltonMandateSettings = Field(default_factory=DaltonMandateSettings)
    publish: DaltonPublishConfig = Field(default_factory=DaltonPublishConfig)
    autonomy: DaltonAutonomyConfig = Field(default_factory=DaltonAutonomyConfig)
    conversations: DaltonConversationsConfig = Field(
        default_factory=DaltonConversationsConfig
    )
    network: DaltonNetworkConfig = Field(default_factory=DaltonNetworkConfig)
    weixin: DaltonWeixinConfig = Field(default_factory=DaltonWeixinConfig)
    stop_backup_attach_timeout_s: float = Field(default=60.0, gt=0)
    stop_backup_total_timeout_s: float = Field(default=120.0, gt=0)
    stop_backup_close_timeout_s: float = Field(default=10.0, gt=0)


def _merge_dalton_yaml(
    base: dict[str, Any],
    overlay: dict[str, Any],
    *,
    path: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Deep-merge ``dalton.core.yaml`` over ``dalton.yaml``.

    Nested mappings merge key-by-key, lists replace outright, and
    ``models.probe_models`` replaces wholesale so core clears Everflow's
    ``*-oauth`` probe entries cleanly.
    """
    merged = dict(base)
    for key, value in overlay.items():
        cur_path = (*path, key)
        if value is None:
            continue
        if cur_path == ("models", "probe_models") and isinstance(value, dict):
            merged[key] = dict(value)
        elif isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_dalton_yaml(merged[key], value, path=cur_path)
        else:
            merged[key] = value
    return merged


@lru_cache(maxsize=4)
def _load_profile_dalton_raw(profile: DeploymentProfile) -> dict[str, Any]:
    """Load merged raw YAML mapping for ``profile`` without mutating module state."""
    if not DALTON_YAML_PATH.exists():
        return {}
    raw: dict[str, Any] = yaml.safe_load(DALTON_YAML_PATH.read_text(encoding="utf-8")) or {}
    if profile is DeploymentProfile.CORE and DALTON_CORE_YAML_PATH.exists():
        core_raw = yaml.safe_load(DALTON_CORE_YAML_PATH.read_text(encoding="utf-8")) or {}
        if not isinstance(core_raw, dict):
            raise ValueError(f"{DALTON_CORE_YAML_PATH} must be a mapping of config keys")
        raw = _merge_dalton_yaml(raw, core_raw)
    return raw


@lru_cache(maxsize=4)
def _load_profile_dalton_config(profile: DeploymentProfile) -> DaltonConfig:
    """Load and cache ``src/dalton/dalton.yaml`` (plus ``dalton.core.yaml`` in core profile)."""
    raw = _load_profile_dalton_raw(profile)
    if not raw:
        return DaltonConfig()
    return DaltonConfig.model_validate(raw)


def get_yaml_capabilities(profile: DeploymentProfile | None = None) -> dict[str, bool]:
    """Return optional ``capabilities:`` boolean overrides from the merged profile YAML.

    Kept outside ``DaltonConfig`` so ``DaltonConfig.model_dump()`` stays
    byte-identical for Everflow parity while still allowing ``dalton.yaml`` /
    ``dalton.core.yaml`` to declare capability overrides.
    """
    active = resolve_profile() if profile is None else profile
    raw = _load_profile_dalton_raw(active)
    caps_raw = raw.get("capabilities")
    if not isinstance(caps_raw, dict):
        return {}
    out: dict[str, bool] = {}
    for key, val in caps_raw.items():
        if isinstance(key, str) and isinstance(val, bool):
            out[key.strip().lower()] = val
    return out


_NEUTRAL_BRAND_NAME = "Dalton"
_NEUTRAL_BRAND_MARK = "langalpha"


def _yaml_brand_value(key: str) -> str:
    """Return ``brand.<key>`` from the merged profile YAML, or ``""``."""
    brand = _load_profile_dalton_raw(resolve_profile()).get("brand")
    if not isinstance(brand, dict):
        return ""
    value = brand.get(key)
    return value.strip() if isinstance(value, str) else ""


def get_default_brand_name() -> str:
    """Return the profile's brand name before any ``BRAND_NAME`` override (``brand.name`` in the profile YAML)."""
    return _yaml_brand_value("name") or _NEUTRAL_BRAND_NAME


def get_brand_name() -> str:
    """Return the deployment public brand name (``BRAND_NAME`` env, else :func:`get_default_brand_name`)."""
    explicit = os.getenv("BRAND_NAME", "").strip()
    if explicit:
        return explicit
    return get_default_brand_name()


def get_bot_name() -> str:
    """Return the chat bot's name in UI copy (``brand.bot_name`` in the profile YAML); ``""`` follows the brand name."""
    return _yaml_brand_value("bot_name")


def get_brand_mark() -> str:
    """Return the logo key the frontend shows (``brand.mark`` in the profile YAML)."""
    return _yaml_brand_value("mark") or _NEUTRAL_BRAND_MARK


def get_profile_dalton_config(profile: DeploymentProfile) -> DaltonConfig:
    """Return the file-backed ``DaltonConfig`` for an explicit deployment ``profile``."""
    return _load_profile_dalton_config(profile)


def _load_base_dalton_config() -> DaltonConfig:
    """Return the cached file config for the active profile.

    Kept argument-free because tests replace it to inject a base config.
    """
    return _load_profile_dalton_config(resolve_profile())


def get_dalton_config() -> DaltonConfig:
    """Return DaltonConfig for the active profile with runtime env overrides applied (L39)."""
    base = _load_base_dalton_config()
    updates: dict[str, Any] = {}
    env_tz = os.getenv("DALTON_TIMEZONE", "").strip()
    if env_tz:
        updates["timezone"] = env_tz
    if updates:
        return base.model_copy(update=updates)
    return base


def _clear_dalton_config_caches() -> None:
    _load_profile_dalton_raw.cache_clear()
    _load_profile_dalton_config.cache_clear()


get_dalton_config.cache_clear = _clear_dalton_config_caches  # type: ignore[attr-defined]


get_dalton_settings = get_dalton_config


def get_deployment_timezone() -> str:
    """The deployment's IANA timezone (``timezone`` setting), or ``UTC`` when it doesn't load."""
    from zoneinfo import ZoneInfo

    name = str(get_dalton_config().timezone or "").strip()
    try:
        ZoneInfo(name)
    except (ValueError, KeyError, OSError):
        return "UTC"
    return name


def get_dalton_mandate_settings() -> DaltonMandateSettings:
    """Return configured `DaltonMandateSettings` (§5, §12.1, §12.8)."""
    return get_dalton_config().mandate


def is_dalton_enabled() -> bool:
    """Whether Dalton features are enabled in this deployment."""
    env_flag = os.getenv("DALTON_ENABLED")
    if env_flag is not None:
        return parse_env_bool(env_flag)
    return get_dalton_config().enabled


_CHANNEL_ADAPTER_CAPABILITY: dict[str, str] = {
    "DALTON_FEISHU_ENABLED": "channel_feishu",
    "DALTON_DISCORD_ENABLED": "channel_discord",
    "DALTON_WEIXIN_ENABLED": "channel_weixin",
}


def resolve_runtime_boolean_setting(
    name: str,
    *,
    input_kind: str = "boolean",
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    host_mode: str | None = None,
) -> bool:
    """Shared runtime resolver for Dalton boolean switches (used by runtime callers and admin GET).

    Evaluates the active process environment (``os.environ`` unless overridden), profile YAML
    defaults, explicit empty-string semantics, and ``HOST_MODE`` gates identically across runtime
    and admin status views.
    """
    env = os.environ if environ is None else environ
    active_host_mode = HOST_MODE if host_mode is None else host_mode

    if name == "DALTON_BUDGET_GATE":
        return active_host_mode == "oss" and (env.get("DALTON_BUDGET_GATE") or "").strip() == "1"

    if name == "DALTON_ARTIFACT_PUBLISHING_ENABLED":
        env_flag = env.get("DALTON_ARTIFACT_PUBLISHING_ENABLED")
        if env_flag is not None:
            return parse_env_bool(env_flag)
        cfg = get_profile_dalton_config(profile) if profile is not None else get_dalton_config()
        return bool(cfg.artifact_publishing.enabled)

    if name == "DALTON_COLLEAGUE_DISPATCH_ENABLED":
        from src.dalton.capabilities import CapabilityId, effective_capabilities

        caps = effective_capabilities(profile=profile, environ=env)
        if CapabilityId.COLLEAGUE_SHARING not in caps:
            return False
        env_flag = env.get("DALTON_COLLEAGUE_DISPATCH_ENABLED")
        if env_flag is not None:
            return parse_env_bool(env_flag)
        cfg = get_profile_dalton_config(profile) if profile is not None else get_dalton_config()
        return bool(cfg.colleague_dispatch.enabled)

    if name.startswith("DALTON_CAP_"):
        from src.dalton.capabilities import CapabilityId, effective_capabilities

        cap_slug = name[len("DALTON_CAP_") :].lower()
        try:
            cap_id = CapabilityId(cap_slug)
        except ValueError:
            cap_id = None
        if cap_id is not None:
            return cap_id in effective_capabilities(profile=profile, environ=env)

    if name in _CHANNEL_ADAPTER_CAPABILITY:
        # A gateway adapter switch never saved follows its channel capability.
        # The gateway runtime-credentials payload reads it through here too.
        from src.dalton.capabilities import CapabilityId, effective_capabilities

        cap_id = CapabilityId(_CHANNEL_ADAPTER_CAPABILITY[name])
        if cap_id not in effective_capabilities(profile=profile, environ=env):
            return False
        raw_adapter = env.get(name)
        if raw_adapter is None or not raw_adapter.strip():
            return True
        return parse_env_bool(raw_adapter)

    if name in (
        "DALTON_STATUS_FEEDBACK_ENABLED",
        "DALTON_FEISHU_STATUS_FEEDBACK_ENABLED",
        "DALTON_DISCORD_STATUS_FEEDBACK_ENABLED",
        "DALTON_WEIXIN_STATUS_FEEDBACK_ENABLED",
    ):
        raw_fb = env.get(name)
        if raw_fb is None or not raw_fb.strip():
            return True
        return parse_env_bool(raw_fb)

    raw = env.get(name)
    if input_kind == "boolean_one":
        return raw is not None and raw.strip() == "1"
    return parse_env_bool(raw)


def is_colleague_dispatch_enabled() -> bool:
    """Whether colleague workspace task dispatch & questioning (d020) is enabled.

    Requires ``CapabilityId.COLLEAGUE_SHARING`` to be active in addition to the
    dispatch toggle (§2.3, §5.2.4).
    """
    return resolve_runtime_boolean_setting("DALTON_COLLEAGUE_DISPATCH_ENABLED")


def is_computer_cli_tokens_enabled() -> bool:
    """Whether #656's per-computer CLI tokens (`lac1.*`) are enabled (sync3 B9)."""
    env_flag = os.getenv("DALTON_COMPUTER_CLI_TOKENS_ENABLED")
    if env_flag is not None:
        return parse_env_bool(env_flag)
    return get_dalton_config().computer_cli_tokens.enabled


def is_artifact_publishing_enabled() -> bool:
    """Whether #666's artifact publishing, versions and file comments are enabled (sync3 B11)."""
    return resolve_runtime_boolean_setting("DALTON_ARTIFACT_PUBLISHING_ENABLED")


def is_problem_reports_enabled() -> bool:
    """Whether problem report submission and thumb-down forwarding are enabled (default False)."""
    env_flag = os.getenv("DALTON_PROBLEM_REPORTS_ENABLED")
    if env_flag is not None:
        return parse_env_bool(env_flag)
    return get_dalton_config().problem_reports.enabled


def is_widget_ssr_enabled() -> bool:
    """Whether #893's ShowWidget server-side Chromium render check is enabled (default False)."""
    env_flag = os.getenv("DALTON_WIDGET_SSR_ENABLED")
    if env_flag is not None:
        return parse_env_bool(env_flag)
    return get_dalton_config().widget_render.enabled


def is_coverage_units_enabled() -> bool:
    """Whether the coverage-unit registry (`dalton_coverage_units`, d023) takes part in identity resolution."""
    from src.dalton.capabilities import CapabilityId, has_capability

    if not has_capability(CapabilityId.COLLEAGUE_SHARING):
        return False
    env_flag = os.getenv("DALTON_COVERAGE_UNITS_ENABLED")
    if env_flag is not None:
        return parse_env_bool(env_flag)
    return get_dalton_config().coverage_units.enabled


def is_data_jobs_enabled() -> bool:
    """Whether the OC-1 deterministic data tasks scheduler loop is enabled.

    ``DALTON_CAP_DATA_JOBS`` / profile config controls whether the data-jobs
    feature exists; ``DALTON_DATA_JOBS_ENABLED`` keeps its original meaning of
    pausing/resuming only the background scheduler loop.
    """
    if not is_dalton_enabled():
        return False
    from src.dalton.capabilities import CapabilityId, has_capability

    if not has_capability(CapabilityId.DATA_JOBS):
        return False
    env_flag = os.getenv("DALTON_DATA_JOBS_ENABLED")
    if env_flag is not None:
        return parse_env_bool(env_flag)
    return True




def get_data_task_min_free_mem_mb() -> int:
    """Return the minimum free host memory (MB) required before launching a container data task (§2.2.2)."""
    raw = os.getenv("DALTON_DATA_TASK_MIN_FREE_MEM_MB", "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    return int(get_dalton_config().data_jobs.min_free_mem_mb)


def get_dalton_host_var_dir() -> str:
    """Return the host-side ``var/dalton`` directory for Docker bind mounts (§2.1.3)."""
    raw = os.getenv("DALTON_HOST_VAR_DIR", "").strip()
    if raw:
        return raw
    return str(REPO_ROOT / "var" / "dalton")


def get_dalton_backend_var_dir() -> str:
    """Return the backend's ``var/dalton`` path (§2.1.3, §4.1.1); ``/app/var/dalton`` in the container."""
    raw = os.getenv("DALTON_BACKEND_VAR_DIR", "").strip()
    if raw:
        return raw
    return str(REPO_ROOT / "var" / "dalton")


def is_budget_gate_enabled() -> bool:
    """Whether LocalBudgetPort is active (OSS mode + DALTON_BUDGET_GATE=1)."""
    return resolve_runtime_boolean_setting("DALTON_BUDGET_GATE")


is_dalton_budget_gate_enabled = is_budget_gate_enabled


SUPABASE_PUBLISHABLE_KEY: str = os.getenv("SUPABASE_PUBLISHABLE_KEY", "")
_IMPORT_SUPABASE_PUBLISHABLE_KEY = SUPABASE_PUBLISHABLE_KEY


def get_supabase_publishable_key() -> str:
    """Return ``SUPABASE_PUBLISHABLE_KEY`` from environment or settings."""
    from src.config import settings as app_settings

    app_val = getattr(app_settings, "SUPABASE_PUBLISHABLE_KEY", None)
    if isinstance(app_val, str) and app_val.strip():
        return app_val.strip()
    if SUPABASE_PUBLISHABLE_KEY != _IMPORT_SUPABASE_PUBLISHABLE_KEY:
        return SUPABASE_PUBLISHABLE_KEY.strip()
    return os.getenv("SUPABASE_PUBLISHABLE_KEY", SUPABASE_PUBLISHABLE_KEY).strip()


VALID_DALTON_AUTH_MODES: frozenset[str] = frozenset({"local", "supabase", "oss"})
MIN_JWT_SIGNING_SECRET_BYTES: int = 32
MIN_TRANSCRIPTION_TICKET_SECRET_BYTES: int = 32


def get_dalton_auth_mode() -> str:
    """Return ``DALTON_AUTH_MODE`` normalized to lowercase.

    Defaults to ``local`` under ``DALTON_PROFILE=core`` and ``oss`` under Everflow.
    """
    raw = os.getenv("DALTON_AUTH_MODE")
    if raw is not None and raw.strip():
        return raw.strip().lower()
    if resolve_profile() is DeploymentProfile.CORE:
        return "local"
    return "oss"


def get_jwt_signing_secret() -> str:
    """Return ``JWT_SIGNING_SECRET`` from environment (stripped, empty if unset)."""
    return os.getenv("JWT_SIGNING_SECRET", "").strip()


def get_dalton_trusted_proxy_hops() -> int:
    """Return number of trusted reverse-proxy hops for ``X-Forwarded-For`` (default ``0`` = peer IP only)."""
    raw = os.getenv("DALTON_TRUSTED_PROXY_HOPS", "").strip()
    if not raw:
        return 0
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def get_dalton_auth_cookie_secure_mode() -> str:
    """Return cookie ``Secure`` policy: ``'true'``, ``'false'``, or ``'auto'`` (default)."""
    raw = os.getenv("DALTON_AUTH_COOKIE_SECURE", "").strip().lower()
    if raw in ("1", "true", "yes", "always"):
        return "true"
    if raw in ("0", "false", "no", "never"):
        return "false"
    return "auto"


def is_core_oss_auth_explicitly_allowed() -> bool:
    """Return True when ``DALTON_ALLOW_DEV_OSS_AUTH`` explicitly permits ``oss`` under core profile."""
    return parse_env_bool(os.getenv("DALTON_ALLOW_DEV_OSS_AUTH"))


def _parse_http_origin_tuple(raw: str) -> tuple[str, str, int] | None:
    """Parse an http(s) URL into ``(scheme, lowercase_host, effective_port)``."""
    from urllib.parse import urlparse

    cleaned = str(raw or "").strip()
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    return (scheme, host, effective_port)


def _is_loopback_bind_address(raw: str) -> bool:
    """Return True iff ``raw`` is an explicit loopback bind host (``127.0.0.0/8``, ``::1``, or ``localhost``)."""
    cleaned = raw.strip()
    if not cleaned:
        return True
    if cleaned.startswith("[") and cleaned.endswith("]"):
        inner = cleaned[1:-1].strip()
        try:
            return ipaddress.IPv6Address(inner).is_loopback
        except ValueError:
            return False
    if cleaned.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def validate_dalton_auth_config() -> str:
    """Fail-closed startup validation for ``DALTON_AUTH_MODE`` (Standalone Core §4.2 #1).

    Raises :class:`DaltonStartupConfigError` with remediation instructions when:
    - ``DALTON_AUTH_MODE`` is not in ``{"local", "supabase", "oss"}``;
    - ``HOST_MODE=platform`` is combined with ``DALTON_AUTH_MODE=local``;
    - ``DALTON_AUTH_MODE=local`` lacks a ``JWT_SIGNING_SECRET`` of at least 32 bytes;
    - ``DALTON_AUTH_MODE=local`` has cross-origin frontend and API URLs configured;
    - ``DALTON_AUTH_MODE=local`` has transcription enabled without a dedicated
      ``DALTON_TRANSCRIPTION_TICKET_SECRET`` (>= 32 bytes);
    - ``DALTON_PROFILE=core`` sets a non-loopback ``DALTON_EDGE_TLS_BIND`` with
      an authentication mode other than ``local``;
    - ``DALTON_PROFILE=core`` uses ``DALTON_AUTH_MODE=oss`` without
      ``DALTON_ALLOW_DEV_OSS_AUTH=1``.
    """
    from src.config import settings as app_settings
    from src.dalton.profile import DaltonStartupConfigError

    profile = resolve_profile()
    mode = get_dalton_auth_mode()
    if mode not in VALID_DALTON_AUTH_MODES:
        raise DaltonStartupConfigError(
            f"Invalid DALTON_AUTH_MODE={mode!r}. "
            "Supported values are 'local', 'supabase', and 'oss'. "
            "Set DALTON_AUTH_MODE=local for standalone core deployments, "
            "DALTON_AUTH_MODE=supabase for Everflow, or DALTON_AUTH_MODE=oss for local dev."
        )
    if app_settings.HOST_MODE == "platform" and mode == "local":
        raise DaltonStartupConfigError(
            "Invalid auth configuration: DALTON_AUTH_MODE=local cannot be combined "
            "with HOST_MODE=platform. Set HOST_MODE=oss for standalone local auth, "
            "or unset DALTON_AUTH_MODE when running in platform mode."
        )
    if mode == "local":
        secret_bytes = len(get_jwt_signing_secret().encode("utf-8"))
        if secret_bytes < MIN_JWT_SIGNING_SECRET_BYTES:
            raise DaltonStartupConfigError(
                f"DALTON_AUTH_MODE=local requires JWT_SIGNING_SECRET with at least "
                f"{MIN_JWT_SIGNING_SECRET_BYTES} bytes (got {secret_bytes}). "
                "Generate one with `openssl rand -hex 32` and set JWT_SIGNING_SECRET in .env."
            )
        # Local auth uses an HttpOnly SameSite=Lax refresh cookie + strict Origin check,
        # so the web frontend and backend API must be served from the same origin.
        api_candidates: list[tuple[str, str, tuple[str, str, int]]] = []
        for api_key in ("SERVER_BASE_URL", "VITE_API_BASE_URL"):
            raw_api = os.getenv(api_key, "").strip()
            api_origin = _parse_http_origin_tuple(raw_api)
            if api_origin is not None:
                api_candidates.append((api_key, raw_api, api_origin))
        frontend_candidates: list[tuple[str, str, tuple[str, str, int]]] = []
        for fe_key in ("DALTON_FRONTEND_URL", "PUBLIC_APP_URL", "FRONTEND_URL"):
            raw_fe = os.getenv(fe_key, "").strip()
            fe_origin = _parse_http_origin_tuple(raw_fe)
            if fe_origin is not None:
                frontend_candidates.append((fe_key, raw_fe, fe_origin))
        for fe_key, raw_fe, fe_origin in frontend_candidates:
            for api_key, raw_api, api_origin in api_candidates:
                if fe_origin != api_origin:
                    raise DaltonStartupConfigError(
                        "DALTON_AUTH_MODE=local only supports same-origin frontend and API "
                        f"deployments ({fe_key}={raw_fe!r} conflicts with {api_key}={raw_api!r}). "
                        "Serve both the frontend and /api/* behind the same origin (for example "
                        "via Caddy edge gateway) and align PUBLIC_APP_URL / DALTON_FRONTEND_URL "
                        "with SERVER_BASE_URL."
                    )
        if parse_env_bool(os.getenv("DALTON_TRANSCRIPTION_ENABLED")):
            ticket_secret_bytes = len(
                get_dalton_transcription_ticket_secret().encode("utf-8")
            )
            if ticket_secret_bytes < MIN_TRANSCRIPTION_TICKET_SECRET_BYTES:
                raise DaltonStartupConfigError(
                    "DALTON_AUTH_MODE=local with DALTON_TRANSCRIPTION_ENABLED=true requires "
                    f"a dedicated DALTON_TRANSCRIPTION_TICKET_SECRET of at least "
                    f"{MIN_TRANSCRIPTION_TICKET_SECRET_BYTES} bytes (got {ticket_secret_bytes}). "
                    "Generate one with `openssl rand -hex 32`."
                )
    edge_tls_bind = os.getenv("DALTON_EDGE_TLS_BIND", "").strip()
    if (
        profile is DeploymentProfile.CORE
        and edge_tls_bind
        and not _is_loopback_bind_address(edge_tls_bind)
        and mode != "local"
    ):
        raise DaltonStartupConfigError(
            f"Non-loopback DALTON_EDGE_TLS_BIND={edge_tls_bind!r} under "
            f"DALTON_PROFILE=core requires DALTON_AUTH_MODE=local (got {mode!r}). "
            "Set DALTON_AUTH_MODE=local (with a >=32-byte JWT_SIGNING_SECRET and "
            "VITE_DALTON_AUTH=local) to listen on a non-loopback address, or set "
            "DALTON_EDGE_TLS_BIND=127.0.0.1 (or [::1] for IPv6) for loopback-only access."
        )
    if profile is DeploymentProfile.CORE and mode == "oss":
        if not is_core_oss_auth_explicitly_allowed():
            raise DaltonStartupConfigError(
                "DALTON_AUTH_MODE=oss (passwordless local-dev-user) is refused under "
                "DALTON_PROFILE=core. Set DALTON_AUTH_MODE=local (the core default), "
                "or set DALTON_ALLOW_DEV_OSS_AUTH=1 explicitly for local development/CI."
            )
    return mode


def is_dalton_local_auth_enabled() -> bool:
    """Whether Dalton local account authentication is active in OSS mode."""
    from src.config import settings as app_settings

    return app_settings.HOST_MODE == "oss" and get_dalton_auth_mode() == "local"


def is_dalton_supabase_auth_enabled() -> bool:
    """Whether Dalton Supabase authentication + email allowlist is active in OSS mode.

    Returns True whenever ``HOST_MODE == 'oss'`` and ``DALTON_AUTH_MODE == 'supabase'``
    so a missing ``SUPABASE_URL`` enters the Dalton auth path and fails closed with 503
    instead of falling back to passwordless ``local-dev-user``.
    """
    from src.config import settings as app_settings

    return app_settings.HOST_MODE == "oss" and get_dalton_auth_mode() == "supabase"


def is_dalton_single_user_oss_mode() -> bool:
    """显式单人回环模式：HOST_MODE == 'oss' 且 DALTON_AUTH_MODE == 'oss'。"""
    from src.config import settings as app_settings

    return app_settings.HOST_MODE == "oss" and get_dalton_auth_mode() == "oss"


def is_dalton_auth_enabled() -> bool:
    """Whether Dalton multi-user authentication (``supabase`` or ``local``) is active in OSS mode."""
    return is_dalton_supabase_auth_enabled() or is_dalton_local_auth_enabled()


def get_dalton_operator_llm_endpoints() -> tuple[str, ...]:
    """Return operator-allowlisted LLM base URLs from ``DALTON_OPERATOR_LLM_ENDPOINTS`` (comma-separated)."""
    raw = os.getenv("DALTON_OPERATOR_LLM_ENDPOINTS", "")
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def is_dalton_sharing_auth_enabled() -> bool:
    """Whether colleague workspace sharing & cross-workspace agent access is active.

    Requires ``CapabilityId.COLLEAGUE_SHARING`` and Dalton multi-user auth
    (``supabase``, or ``local`` now that Batch 4b wires ``dalton_user_roles``
    and ``require_team_reader``).
    """
    from src.dalton.capabilities import CapabilityId, has_capability

    if not has_capability(CapabilityId.COLLEAGUE_SHARING):
        return False
    return is_dalton_auth_enabled()


def is_dalton_multiuser_auth_enabled() -> bool:
    """Whether multi-user authentication (Supabase or local multi-user) is active.

    Used for public share link & artifact publish role checks independent of
    the colleague workspace sharing capability switch.
    """
    return is_dalton_supabase_auth_enabled() or is_dalton_local_auth_enabled()


def get_disabled_providers() -> set[str]:
    """Return disabled provider IDs from `DALTON_DISABLED_PROVIDERS` or `dalton.yaml` (L17, P0N.8)."""
    env_raw = os.getenv("DALTON_DISABLED_PROVIDERS")
    if env_raw is not None:
        return {p.strip() for p in env_raw.split(",") if p.strip()}
    return {p.strip() for p in get_dalton_config().models.disabled_providers if p.strip()}


def get_assist_fallback_models() -> list[str]:
    """Return configured assist fallback model(s) from env or `dalton.yaml` `models.assist_fallback_model` (P0J.J2)."""
    env_raw = os.getenv("DALTON_ASSIST_FALLBACK_MODEL")
    if env_raw is not None:
        return [m.strip() for m in env_raw.split(",") if m.strip()]
    raw = get_dalton_config().models.assist_fallback_model
    if isinstance(raw, str):
        return [m.strip() for m in raw.split(",") if m.strip()]
    if isinstance(raw, list):
        return [str(m).strip() for m in raw if str(m).strip()]
    return []


def get_x_search_model() -> str:
    """Return configured direct X search model from ``dalton.yaml`` ``web_search.x_search_model``."""
    configured = str(get_dalton_config().web_search.x_search_model or "").strip()
    return configured or str(DaltonWebSearchConfig.model_fields["x_search_model"].default)


def get_gemini_grounding_model() -> str:
    """Return configured Gemini grounding default model from ``dalton.yaml`` ``web_search.gemini_grounding_model``."""
    configured = str(get_dalton_config().web_search.gemini_grounding_model or "").strip()
    return configured or str(DaltonWebSearchConfig.model_fields["gemini_grounding_model"].default)


def get_fake_ip_networks() -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Return the configured fake-IP ranges the in-house fetch guard may let through.

    Empty when Dalton is disabled, so the guard keeps upstream behaviour.
    """
    if not is_dalton_enabled():
        return ()
    return tuple(ipaddress.ip_network(c) for c in get_dalton_config().network.fake_ip_cidrs)


def get_fake_ip_real_resolvers() -> list[str]:
    """Return the DoH endpoints used to look up a fake-IP host's real addresses."""
    return list(get_dalton_config().network.fake_ip_real_resolver)


def log_dalton_startup_warnings() -> None:
    """Log prominent startup warnings for budget gate, Everflow APP_ENV, and SEC identity."""
    if not is_dalton_enabled():
        return
    profile = resolve_profile()
    if not is_budget_gate_enabled():
        logger.warning(
            "DALTON WARNING (G1.4): Local daily USD budget gate is NOT enabled "
            "(HOST_MODE=%r, DALTON_BUDGET_GATE=%r). Set DALTON_BUDGET_GATE=1 to enforce daily caps.",
            HOST_MODE,
            os.getenv("DALTON_BUDGET_GATE", ""),
        )
    if profile is DeploymentProfile.EVERFLOW:
        app_env = os.getenv("APP_ENV", "").strip()
        if app_env != "dalton":
            logger.warning(
                "DALTON WARNING (G7.1): APP_ENV=%r is not 'dalton'. "
                "agent_config.dalton.yaml is not active and MCP call_timeout_s will fall back to 65s!",
                app_env,
            )
    sec_identity, sec_configured = resolve_sec_user_agent()
    if not sec_configured:
        logger.warning(
            "DALTON WARNING: Neither SEC_USER_AGENT nor EDGAR_IDENTITY is set. "
            "Falling back to neutral placeholder %r; configure SEC_USER_AGENT "
            "(or EDGAR_IDENTITY) as '<Organization> <contact_email>' for SEC EDGAR fair-access compliance.",
            sec_identity,
        )
    if os.getenv("DALTON_DISCORD_BRIDGE_MCP_URL", "").strip():
        logger.warning(
            "DALTON WARNING: DALTON_DISCORD_BRIDGE_MCP_URL is deprecated and ignored; "
            "use DALTON_DISCORD_HISTORY_MCP_URL instead."
        )


XAI_OAUTH_CLIENT_ID: str = os.getenv("DALTON_XAI_OAUTH_CLIENT_ID", "")
_IMPORT_XAI_OAUTH_CLIENT_ID = XAI_OAUTH_CLIENT_ID


def get_xai_oauth_client_id() -> str:
    """Return ``DALTON_XAI_OAUTH_CLIENT_ID`` from environment (no default value)."""
    if XAI_OAUTH_CLIENT_ID != _IMPORT_XAI_OAUTH_CLIENT_ID:
        return XAI_OAUTH_CLIENT_ID.strip()
    return os.getenv("DALTON_XAI_OAUTH_CLIENT_ID", XAI_OAUTH_CLIENT_ID).strip()


# cli-chat-proxy rejects clients below its minimum with HTTP 426 (1.0.4 was refused on
# 2026-10-23, minimum 1.0.13). Track the installed Grok CLI; override with the env var.
DEFAULT_XAI_GROK_CLIENT_VERSION = "1.0.67"
# The Codex backend hides models newer than the client it believes it serves:
# at 0.164.0 a ChatGPT subscription lists no GPT-6.2 model, at 0.170.0 it lists
# both (2026-11-18). One value for the request path and the model list.
DEFAULT_CODEX_CLIENT_VERSION = "0.170.0"


def get_codex_client_version() -> str:
    """Return the Codex CLI version Dalton presents to the codex backend."""
    raw = os.getenv("DALTON_CODEX_CLIENT_VERSION", "").strip()
    return raw or DEFAULT_CODEX_CLIENT_VERSION


def get_xai_grok_client_version() -> str:
    """Return the Grok CLI version sent as ``x-grok-client-version``."""
    raw = os.getenv("DALTON_XAI_GROK_CLIENT_VERSION", "").strip()
    return raw or DEFAULT_XAI_GROK_CLIENT_VERSION


def get_dalton_researchdata_url() -> str:
    """Return ``DALTON_RESEARCHDATA_URL`` from environment (empty string if unset or capability disabled)."""
    from src.dalton.capabilities import CapabilityId, has_capability

    if not has_capability(CapabilityId.RESEARCHDATA_BRIDGE):
        return ""
    url = os.getenv("DALTON_RESEARCHDATA_URL", "").strip()
    return url.replace("{HOST_IP}", HOST_IP) if url else ""


def _extract_bridge_origin_from_url(
    raw_url: str,
    *,
    host_override: str | None = None,
) -> str | None:
    """Parse ``scheme://host[:port]`` origin from a researchdata URL supporting ``.../mcp`` and ``/mcp/...``."""
    from urllib.parse import urlparse, urlunparse

    cleaned = str(raw_url or "").strip()
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    if not parsed.scheme or not parsed.hostname:
        return None
    path = parsed.path or ""
    if not (
        path == "/mcp"
        or path.startswith("/mcp/")
        or path.endswith("/mcp")
        or "/mcp/" in path
    ):
        return None
    target_host = host_override or parsed.hostname
    if parsed.port:
        netloc = f"{target_host}:{parsed.port}"
    elif host_override:
        netloc = f"{target_host}:8960"
    else:
        netloc = target_host
    return urlunparse((parsed.scheme, netloc, "", "", "", "")).rstrip("/")


def get_dalton_bridge_token() -> str:
    """Return ``DALTON_BRIDGE_TOKEN`` from environment or parsed from ``DALTON_RESEARCHDATA_URL``."""
    from urllib.parse import urlparse

    tok = os.getenv("DALTON_BRIDGE_TOKEN", "").strip()
    if tok:
        return tok
    rd_url = get_dalton_researchdata_url()
    if not rd_url:
        return ""
    parsed_path = urlparse(rd_url).path or ""
    if "/mcp/" in parsed_path:
        return parsed_path.split("/mcp/", 1)[1].strip("/")
    return ""


def get_dalton_bridge_admin_token() -> str:
    """Return ``DALTON_BRIDGE_ADMIN_TOKEN`` from environment (empty string if unset)."""
    return os.getenv("DALTON_BRIDGE_ADMIN_TOKEN", "").strip()


def get_market_digest_owner_user_id() -> str | None:
    """Return the operator user allowed to read prepared market-digest batches.

    ``DALTON_MARKET_DIGEST_OWNER_ID`` must be one hyphenated UUID. Blank,
    malformed, and non-canonical values return None. There is no default user.
    """
    raw = os.getenv("DALTON_MARKET_DIGEST_OWNER_ID", "").strip()
    if len(raw) != 36:
        return None
    try:
        parsed = uuid.UUID(raw)
    except (TypeError, ValueError, AttributeError):
        return None
    canonical = str(parsed)
    if canonical != raw.lower():
        return None
    return canonical


def get_ai_finance_owner_user_id() -> str | None:
    """Return the operator user allowed to prepare AI-finance batches.

    ``DALTON_AI_FINANCE_OWNER_USER_ID`` must be one hyphenated UUID. Blank,
    malformed, and non-canonical values return None. There is no default user.
    """
    raw = os.getenv("DALTON_AI_FINANCE_OWNER_USER_ID", "").strip()
    if len(raw) != 36:
        return None
    try:
        parsed = uuid.UUID(raw)
    except (TypeError, ValueError, AttributeError):
        return None
    canonical = str(parsed)
    if canonical != raw.lower():
        return None
    return canonical


def get_dalton_gcal_backend() -> str:
    """Return the tracker calendar backend channel (``legacy_gws`` or ``official_mcp``).

    Defaults to ``legacy_gws`` when unset so production behavior remains unchanged
    until cutover. Any unknown non-empty value raises ``ValueError`` (fail closed).
    """
    raw = os.getenv("DALTON_GCAL_BACKEND", "").strip().lower()
    if not raw:
        return "legacy_gws"
    if raw in ("legacy_gws", "official_mcp"):
        return raw
    raise ValueError(f"Unsupported DALTON_GCAL_BACKEND value: {raw!r}")


def get_tracker_calendar_owner_id() -> str | None:
    """Return ``DALTON_TRACKER_CALENDAR_OWNER_ID`` (canonical lowercase UUID if UUID, or None if unset)."""
    raw = os.getenv("DALTON_TRACKER_CALENDAR_OWNER_ID", "").strip()
    if not raw:
        return None
    try:
        return str(uuid.UUID(raw))
    except (TypeError, ValueError, AttributeError):
        return raw


def get_tracker_calendar_automation_id() -> str | None:
    """Return ``DALTON_TRACKER_CALENDAR_AUTOMATION_ID`` (canonical lowercase UUID if UUID, or None if unset)."""
    raw = os.getenv("DALTON_TRACKER_CALENDAR_AUTOMATION_ID", "").strip()
    if not raw:
        return None
    try:
        return str(uuid.UUID(raw))
    except (TypeError, ValueError, AttributeError):
        return raw


def get_feishu_public_mailbox_id() -> str:
    """Return ``DALTON_FEISHU_PUBLIC_MAILBOX_ID`` from deployment config (empty string if unset).

    Read-only deployment configuration; never editable from the web UI (§3.2(2)).
    """
    return os.getenv("DALTON_FEISHU_PUBLIC_MAILBOX_ID", "").strip()


VALID_MAIL_INGEST_BACKENDS: frozenset[str] = frozenset(
    {
        "legacy_gws",
        "shadow_compare",
        "shadow_compare_user_only",
        "feishu_user_only",
        "feishu_user_prod_plus_public_shadow",
        "feishu_mail",
        "legacy_gws_plus_feishu_public",
    }
)


def get_dalton_mail_ingest_backend() -> str:
    """Return the market-digest mail ingest backend channel (§4.1(2), §7.4).

    Defaults to ``legacy_gws`` when unset so production Gmail behavior remains
    unchanged until shadow compare or production cutover is explicitly configured.
    Any unknown non-empty value raises ``ValueError`` (fail closed).
    """
    raw = os.getenv("DALTON_MAIL_INGEST_BACKEND", "").strip().lower()
    if not raw:
        return "legacy_gws"
    if raw in VALID_MAIL_INGEST_BACKENDS:
        return raw
    raise ValueError(f"Unsupported DALTON_MAIL_INGEST_BACKEND value: {raw!r}")


def get_internal_service_token() -> str:
    """Return ``INTERNAL_SERVICE_TOKEN`` from environment (empty string if unset)."""
    return os.getenv("INTERNAL_SERVICE_TOKEN", "").strip()


def get_dalton_transcription_token() -> str:
    """Return ``DALTON_TRANSCRIPTION_TOKEN`` from environment (empty string if unset)."""
    return os.getenv("DALTON_TRANSCRIPTION_TOKEN", "").strip()


def get_dalton_research_host_token() -> str:
    """Return sandbox read-only MCP token ``DALTON_RESEARCH_HOST_TOKEN`` (empty string if unset)."""
    return os.getenv("DALTON_RESEARCH_HOST_TOKEN", "").strip()


def get_dalton_research_admin_token() -> str:
    """Return backend-only research host admin token ``DALTON_RESEARCH_ADMIN_TOKEN`` (empty string if unset)."""
    return os.getenv("DALTON_RESEARCH_ADMIN_TOKEN", "").strip()


def get_dalton_host_task_admin_token() -> str:
    """Return backend-only host task daemon admin token ``DALTON_HOST_TASK_ADMIN_TOKEN`` (empty string if unset)."""
    return os.getenv("DALTON_HOST_TASK_ADMIN_TOKEN", "").strip()


def get_dalton_transcription_ticket_secret() -> str:
    """Return ``DALTON_TRANSCRIPTION_TICKET_SECRET`` from environment (empty string if unset)."""
    return os.getenv("DALTON_TRANSCRIPTION_TICKET_SECRET", "").strip()


def is_dalton_transcription_ticket_using_dev_fallback() -> bool:
    """Return True when transcription tickets are signed by the predictable local dev seed.

    Decoupled from ``LANGALPHA_OWNER_SECRET``: whenever ``DALTON_TRANSCRIPTION_TICKET_SECRET``,
    ``INTERNAL_SERVICE_TOKEN``, and ``DALTON_BRIDGE_ADMIN_TOKEN`` are all unset in ``oss``
    auth mode, tickets use the predictable dev seed and MUST be restricted to direct
    loopback non-proxied requests.
    """
    if is_dalton_local_auth_enabled():
        return False
    explicit_seed = (
        get_dalton_transcription_ticket_secret()
        or get_internal_service_token()
        or get_dalton_bridge_admin_token()
    )
    return not explicit_seed and get_dalton_auth_mode() == "oss"


def get_dalton_transcription_ticket_hmac_key() -> bytes | None:
    """Derive the HMAC-SHA256 signing key for per-job transcription tickets.

    - ``local`` mode requires a dedicated ``DALTON_TRANSCRIPTION_TICKET_SECRET`` (no fallback).
    - Predictable dev seed fallback is kept ONLY in explicit ``oss`` development mode.
    """
    if is_dalton_local_auth_enabled():
        seed = get_dalton_transcription_ticket_secret()
    else:
        seed = (
            get_dalton_transcription_ticket_secret()
            or get_internal_service_token()
            or get_dalton_bridge_admin_token()
        )
        if not seed and get_dalton_auth_mode() == "oss":
            seed = f"dalton-local-dev-transcription-ticket-seed:{LOCAL_DEV_USER_ID}"
    if not seed:
        return None
    return hmac.new(
        seed.encode("utf-8"), b"dalton-transcription-ticket-v1", hashlib.sha256
    ).digest()


_LLM_SECRET_ACCESS_TYPES: frozenset[str] = frozenset({"api_key", "coding_plan"})
_UPPER_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


def _is_valid_llm_env_key(raw: Any) -> bool:
    return isinstance(raw, str) and bool(_UPPER_ENV_KEY_RE.fullmatch(raw))


def _read_static_manifest_llm_env_keys() -> tuple[str, ...]:
    """Read all eligible LLM API key env names once from read-only manifests.

    Scans ``src/llms/manifest/providers.json`` and ``src/dalton/llm/native_overlay.json``
    without importing heavy LLM SDKs or querying PostgreSQL.
    """
    repo_src = Path(__file__).resolve().parents[1]
    providers_path = repo_src / "llms" / "manifest" / "providers.json"
    overlay_path = repo_src / "dalton" / "llm" / "native_overlay.json"

    ordered: list[str] = []
    seen: set[str] = set()

    def _add(env_key: Any) -> None:
        if _is_valid_llm_env_key(env_key) and env_key not in seen:
            seen.add(env_key)
            ordered.append(env_key)

    def _scan_provider_config(provider_config: Any) -> None:
        if not isinstance(provider_config, Mapping):
            return
        for _group_key, cfg in provider_config.items():
            if not isinstance(cfg, Mapping):
                continue
            base_at = cfg.get("access_type")
            base_env = cfg.get("env_key")
            base_plat = bool(cfg.get("platform"))
            base_cat_def = bool(cfg.get("catalog_defined"))
            if (
                base_at in _LLM_SECRET_ACCESS_TYPES
                and not base_plat
                and not base_cat_def
            ):
                _add(base_env)
            variants = cfg.get("variants")
            if isinstance(variants, Mapping):
                for _vkey, overrides in variants.items():
                    if not isinstance(overrides, Mapping):
                        continue
                    if overrides.get("catalog_defined") or overrides.get("platform"):
                        continue
                    v_at = overrides.get("access_type", base_at)
                    v_env = overrides.get("env_key", base_env)
                    if v_at in _LLM_SECRET_ACCESS_TYPES:
                        _add(v_env)

    try:
        manifest = json.loads(providers_path.read_text(encoding="utf-8"))
        _scan_provider_config(manifest.get("provider_config"))
    except Exception:
        pass

    try:
        overlay = json.loads(overlay_path.read_text(encoding="utf-8"))
        providers_block = overlay.get("providers")
        if isinstance(providers_block, Mapping):
            _scan_provider_config(providers_block.get("provider_config"))
            prov_variants = providers_block.get("provider_variants")
            if isinstance(prov_variants, Mapping):
                for _group_key, variants_map in prov_variants.items():
                    if not isinstance(variants_map, Mapping):
                        continue
                    for _vkey, overrides in variants_map.items():
                        if not isinstance(overrides, Mapping):
                            continue
                        if overrides.get("catalog_defined") or overrides.get("platform"):
                            continue
                        if overrides.get("access_type") in _LLM_SECRET_ACCESS_TYPES:
                            _add(overrides.get("env_key"))
    except Exception:
        pass

    return tuple(ordered)


# Computed once at startup from read-only manifests; updated in memory on catalog refresh.
STATIC_CATALOG_LLM_SECRET_ENV_NAMES: tuple[str, ...] = _read_static_manifest_llm_env_keys()
_catalog_llm_secret_env_names: tuple[str, ...] = STATIC_CATALOG_LLM_SECRET_ENV_NAMES

_BASE_SERVER_ONLY_CREDENTIAL_ENV_NAMES: frozenset[str] = frozenset(
    {
        "INTERNAL_SERVICE_TOKEN",
        "DALTON_BRIDGE_ADMIN_TOKEN",
        "DALTON_TRANSCRIPTION_TICKET_SECRET",
        "DALTON_TRANSCRIPTION_TOKEN",
        "DALTON_RESEARCH_ADMIN_TOKEN",
        "DALTON_HOST_TASK_ADMIN_TOKEN",
        "DALTON_GOOGLE_OAUTH_CLIENT_SECRET",
        "DALTON_FEISHU_APP_SECRET",
        "DALTON_FEISHU_ENCRYPT_KEY",
        "DALTON_FEISHU_VERIFICATION_TOKEN",
        "TAVILY_API_KEY",
        "SERPER_API_KEY",
        "EXA_API_KEY",
        "BOCHA_API_KEY",
        "PARALLEL_API_KEY",
        "FIRECRAWL_API_KEY",
        "DAYTONA_API_KEY",
        "E2B_API_KEY",
        "DALTON_DISCORD_BOT_TOKEN",
        "GOOGLE_API_KEY",
        "DALTON_EMBEDDING_API_KEY",
        "DALTON_WHISPER_API_KEY",
        "AUTOMATION_WEBHOOK_SECRET",
        "PLUGIN_MARKETPLACE_TOKEN",
        "APNS_PRIVATE_KEY",
        "SENTRY_DSN",
        "LANGSMITH_API_KEY",
        "BYOK_ENCRYPTION_KEY",
        "JWT_SIGNING_SECRET",
        "BOOTSTRAP_SETUP_TOKEN",
        "DALTON_MCP_OAUTH_PRIVATE_KEY_PEM",
    }
)

SERVER_ONLY_CREDENTIAL_ENV_NAMES: frozenset[str] = (
    _BASE_SERVER_ONLY_CREDENTIAL_ENV_NAMES | frozenset(_catalog_llm_secret_env_names)
)


def get_server_only_credential_env_names() -> frozenset[str]:
    """Return the current full server-only secret env-name set shared by sandbox rejection and redaction."""
    return SERVER_ONLY_CREDENTIAL_ENV_NAMES


def get_catalog_llm_secret_env_names() -> tuple[str, ...]:
    """Return the cached full LLM secret env-key tuple (zero DB or ``LLM.get_model_config`` I/O)."""
    return _catalog_llm_secret_env_names


def refresh_catalog_llm_secret_env_names(
    flat_providers: Mapping[str, Any] | None,
) -> tuple[str, ...]:
    """Update the in-memory full secret set when the compiled model catalog refreshes.

    Always preserves all keys from ``STATIC_CATALOG_LLM_SECRET_ENV_NAMES`` so hidden
    or disabled providers remain covered by redaction and sandbox isolation.
    """
    global _catalog_llm_secret_env_names, SERVER_ONLY_CREDENTIAL_ENV_NAMES

    ordered: list[str] = list(STATIC_CATALOG_LLM_SECRET_ENV_NAMES)
    seen: set[str] = set(ordered)
    if isinstance(flat_providers, Mapping):
        for info in flat_providers.values():
            if not isinstance(info, Mapping):
                continue
            if info.get("access_type") not in _LLM_SECRET_ACCESS_TYPES:
                continue
            if info.get("platform") or info.get("catalog_defined"):
                continue
            env_key = info.get("env_key")
            if _is_valid_llm_env_key(env_key) and env_key not in seen:
                seen.add(env_key)
                ordered.append(str(env_key))

    updated = tuple(ordered)
    _catalog_llm_secret_env_names = updated
    SERVER_ONLY_CREDENTIAL_ENV_NAMES = _BASE_SERVER_ONLY_CREDENTIAL_ENV_NAMES | frozenset(
        updated
    )
    return updated


def reset_catalog_llm_secret_env_names_for_test() -> None:
    """Restore the cached LLM secret env-key set back to the startup static manifest snapshot."""
    global _catalog_llm_secret_env_names, SERVER_ONLY_CREDENTIAL_ENV_NAMES
    _catalog_llm_secret_env_names = STATIC_CATALOG_LLM_SECRET_ENV_NAMES
    SERVER_ONLY_CREDENTIAL_ENV_NAMES = _BASE_SERVER_ONLY_CREDENTIAL_ENV_NAMES | frozenset(
        STATIC_CATALOG_LLM_SECRET_ENV_NAMES
    )


SERVER_ONLY_SECRET_MIN_SUBSTRING_LEN: int = 16


def is_server_only_credential_env_name(name: str) -> bool:
    """Return True when ``name`` matches a server-only credential env var (including ``FIRECRAWL_API_KEY_2..N``)."""
    if not isinstance(name, str):
        return False
    cleaned = name.strip()
    if cleaned in SERVER_ONLY_CREDENTIAL_ENV_NAMES:
        return True
    if cleaned.startswith("FIRECRAWL_API_KEY_"):
        suffix = cleaned[len("FIRECRAWL_API_KEY_") :]
        if suffix.isdigit() and int(suffix) >= 2 and not suffix.startswith("0"):
            return True
    return False


_HOST_INFRA_SUBSTRING_MIN16_ENV_NAMES: frozenset[str] = frozenset(
    {
        "AUTOMATION_WEBHOOK_SECRET",
        "SENTRY_DSN",
        "LANGSMITH_API_KEY",
        "BYOK_ENCRYPTION_KEY",
        "JWT_SIGNING_SECRET",
        "BOOTSTRAP_SETUP_TOKEN",
        "DALTON_MCP_OAUTH_PRIVATE_KEY_PEM",
    }
)


def managed_secret_token_values() -> tuple[str, ...]:
    """Non-empty values of the management tokens and server-only secrets that must never leak.

    Includes ``DALTON_BRIDGE_ADMIN_TOKEN``, ``INTERNAL_SERVICE_TOKEN``,
    ``DALTON_TRANSCRIPTION_TICKET_SECRET``, ``DALTON_TRANSCRIPTION_TOKEN``,
    ``DALTON_RESEARCH_ADMIN_TOKEN``, ``DALTON_HOST_TASK_ADMIN_TOKEN``, active deployment credential secrets
    meeting ``MIN_REDACT_SECRET_LEN`` (environment, startup snapshot, and saved snapshot
    via ``active_deployment_secret_values``), and remaining configured host-infrastructure
    values in ``SERVER_ONLY_CREDENTIAL_ENV_NAMES`` meeting ``SERVER_ONLY_SECRET_MIN_SUBSTRING_LEN``
    so short values stay out of substring filters.
    """
    values: list[str] = []
    seen: set[str] = set()
    for token in (
        get_dalton_bridge_admin_token(),
        get_internal_service_token(),
        get_dalton_transcription_ticket_secret(),
        get_dalton_transcription_token(),
        get_dalton_research_admin_token(),
        get_dalton_host_task_admin_token(),
    ):
        if token and token not in seen:
            seen.add(token)
            values.append(token)
    try:
        from src.dalton.deployment_credentials.snapshot import active_deployment_secret_values
        from src.dalton.redaction_limits import MIN_REDACT_SECRET_LEN

        for name, raw in active_deployment_secret_values():
            min_len = (
                SERVER_ONLY_SECRET_MIN_SUBSTRING_LEN
                if name in _HOST_INFRA_SUBSTRING_MIN16_ENV_NAMES
                else MIN_REDACT_SECRET_LEN
            )
            if raw and len(raw) >= min_len and raw not in seen:
                seen.add(raw)
                values.append(raw)
    except Exception:
        pass
    for env_name in sorted(SERVER_ONLY_CREDENTIAL_ENV_NAMES):
        raw = os.getenv(env_name, "").strip()
        if len(raw) >= SERVER_ONLY_SECRET_MIN_SUBSTRING_LEN and raw not in seen:
            seen.add(raw)
            values.append(raw)
    return tuple(values)


def redact_managed_tokens(text: Any) -> Any:
    """Replace each management token's value with ``***`` in a log field.

    Host-side logs can carry plaintext expanded from ``${...}`` config refs
    (a failing MCP server echoing its argv to stderr, an exception message)
    before any sandbox-bound sanitizing runs. Non-strings pass through.
    """
    if not isinstance(text, str):
        return text
    for token in sorted(managed_secret_token_values(), key=len, reverse=True):
        text = text.replace(token, "***")
    return text


_WEIXIN_SECRET_KEYS: frozenset[str] = frozenset(
    {
        "bot_token",
        "encrypted_bot_token",
        "context_token",
        "weixin_context_token",
        "encrypted_weixin_context_token",
        "qrcode",
        "login_qrcode",
        "encrypted_qrcode",
        "qrcode_img_content",
        "login_qrcode_img_content",
        "verify_code",
        "aes_key",
        "aeskey",
        "encrypt_query_param",
        "cdn_key",
        "weixin_media_meta",
        "encrypted_weixin_media_meta",
        "access_token",
        "secret",
        "password",
    }
)

_WEIXIN_SECRET_KV_RE = re.compile(
    r"""(?i)(?:"|')?\b(bot_token|context_token|weixin_context_token|qrcode|login_qrcode|verify_code|aes_?key|encrypt_query_param|access_token|x-service-token)\b(?:"|')?(\s*[=:]\s*)(?:"[^"]*"|'[^']*'|[^\s,&;}\]]+)"""
)


def get_weixin_max_concurrent_accounts() -> int:
    """Return the single-gateway max concurrent Weixin poller slot cap (default 200)."""
    raw = os.getenv("DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS", "").strip()
    if raw:
        try:
            parsed = int(raw)
            if 1 <= parsed <= 5000:
                return parsed
        except ValueError:
            logger.warning(
                "Invalid DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS=%r; falling back to config default.",
                raw,
            )
    return int(get_dalton_config().weixin.max_concurrent_accounts)


def redact_weixin_secrets(value: Any) -> Any:
    """Recursively redact Weixin credentials, QR tickets, verify codes, and CDN keys for logs."""
    if isinstance(value, str):
        scrubbed = redact_managed_tokens(value)
        return _WEIXIN_SECRET_KV_RE.sub(r"\1\2***", scrubbed)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if str(k).strip().lower() in _WEIXIN_SECRET_KEYS:
                out[k] = "***"
            else:
                out[k] = redact_weixin_secrets(v)
        return out
    if isinstance(value, list):
        return [redact_weixin_secrets(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_weixin_secrets(item) for item in value)
    return value


def sanitize_sandbox_env_vars(
    env_vars: dict[str, str],
    servers: Any = None,
) -> dict[str, str]:
    """Strip server-only credential env vars by key name and scrub any sandbox
    environment variable whose key or value contains a managed secret token,
    marking any MCP server carrying one as unavailable (``enabled = False``).
    """
    tokens = managed_secret_token_values()

    def _leaks(text: Any) -> bool:
        if not tokens:
            return False
        s = str(text)
        return any(t in s for t in tokens)

    if servers:
        for server in servers:
            srv_name = getattr(server, "name", None) or "<unknown>"
            leaked = False
            for ek, ev in (getattr(server, "env", None) or {}).items():
                if is_server_only_credential_env_name(str(ek)):
                    leaked = True
                    env_vars.pop(str(ek), None)
                    logger.warning(
                        "Removed server-only credential env var and marked server unavailable: server=%s item=env.%s",
                        srv_name,
                        ek,
                    )
                elif _leaks(ek) or _leaks(ev):
                    leaked = True
                    env_vars.pop(str(ek), None)
                    logger.warning(
                        "Removed sandbox env var containing a management token and marked server unavailable: server=%s item=env.%s",
                        srv_name,
                        ek,
                    )
            if tokens:
                srv_url = getattr(server, "url", None)
                if isinstance(srv_url, str) and _leaks(srv_url):
                    leaked = True
                srv_cmd = getattr(server, "command", None)
                if isinstance(srv_cmd, str) and _leaks(srv_cmd):
                    leaked = True
                for arg_val in getattr(server, "args", None) or ():
                    if _leaks(arg_val):
                        leaked = True
                for hk, hv in (getattr(server, "headers", None) or {}).items():
                    if _leaks(hk) or _leaks(hv):
                        leaked = True
            if leaked:
                try:
                    server.enabled = False
                except Exception:
                    pass

    for k, v in list(env_vars.items()):
        if is_server_only_credential_env_name(str(k)):
            env_vars.pop(k, None)
            logger.warning(
                "Removed server-only credential env var from sandbox env: item=%s",
                k,
            )
        elif _leaks(k) or _leaks(v):
            env_vars.pop(k, None)
            logger.warning(
                "Removed sandbox env var containing a management token: item=%s",
                k,
            )

    return env_vars


def sanitize_mcp_client_config_server(
    server: Any,
    entry: dict[str, Any],
) -> dict[str, Any]:
    """Strip any MCP client config field (``url``, ``headers``, ``command``,
    ``args``, ``env``, ``env_keys``) whose string content contains a management
    token (``DALTON_BRIDGE_ADMIN_TOKEN`` or ``INTERNAL_SERVICE_TOKEN``, by
    value) and mark the server unavailable so it cannot start with one. Each
    token is checked only when set in the environment.
    """
    tokens = managed_secret_token_values()
    if not tokens:
        return entry

    def _leaks(text: Any) -> bool:
        s = str(text)
        return any(t in s for t in tokens)

    srv_name = getattr(server, "name", None) or "<unknown>"
    leaked_items: list[str] = []

    raw_url = getattr(server, "url", None)
    ent_url = entry.get("url")
    if (isinstance(raw_url, str) and _leaks(raw_url)) or (
        isinstance(ent_url, str) and _leaks(ent_url)
    ):
        entry.pop("url", None)
        leaked_items.append("url")

    raw_headers = dict(getattr(server, "headers", None) or {})
    ent_headers = entry.get("headers") if isinstance(entry.get("headers"), dict) else {}
    for hk in list(dict.fromkeys([*raw_headers.keys(), *ent_headers.keys()])):
        hv_raw = raw_headers.get(hk, "")
        hv_ent = ent_headers.get(hk, "")
        if _leaks(hk) or _leaks(hv_raw) or _leaks(hv_ent):
            if isinstance(entry.get("headers"), dict):
                entry["headers"].pop(hk, None)
            leaked_items.append(f"headers.{hk}")

    raw_cmd = getattr(server, "command", None)
    ent_cmd = entry.get("command")
    if (isinstance(raw_cmd, str) and _leaks(raw_cmd)) or (
        isinstance(ent_cmd, str) and _leaks(ent_cmd)
    ):
        entry.pop("command", None)
        leaked_items.append("command")

    raw_args = list(getattr(server, "args", None) or [])
    for idx, arg_val in enumerate(raw_args):
        if _leaks(arg_val):
            leaked_items.append(f"args[{idx}]")
    if isinstance(entry.get("args"), list):
        for idx, arg_val in enumerate(entry["args"]):
            if _leaks(arg_val) and f"args[{idx}]" not in leaked_items:
                leaked_items.append(f"args[{idx}]")
        entry["args"] = [a for a in entry["args"] if not _leaks(a)]

    raw_env = dict(getattr(server, "env", None) or {})
    ent_env = entry.get("env") if isinstance(entry.get("env"), dict) else {}
    for ek in list(dict.fromkeys([*raw_env.keys(), *ent_env.keys()])):
        ev_raw = raw_env.get(ek, "")
        ev_ent = ent_env.get(ek, "")
        if _leaks(ek) or _leaks(ev_raw) or _leaks(ev_ent):
            if isinstance(entry.get("env"), dict):
                entry["env"].pop(ek, None)
            if isinstance(entry.get("env_keys"), list):
                entry["env_keys"] = [
                    k
                    for k in entry["env_keys"]
                    if k != ek and not _leaks(k)
                ]
            leaked_items.append(f"env.{ek}")
    if isinstance(entry.get("env_keys"), list):
        for ek in list(entry["env_keys"]):
            if _leaks(ek):
                entry["env_keys"].remove(ek)
                if f"env.{ek}" not in leaked_items:
                    leaked_items.append(f"env.{ek}")

    if leaked_items:
        for item_name in leaked_items:
            logger.warning(
                "Removed MCP client config item containing a management token and marked server unavailable: server=%s item=%s",
                srv_name,
                item_name,
            )
        try:
            server.enabled = False
        except Exception:
            pass
        entry["enabled"] = False
        entry["available"] = False
        entry.pop("url", None)
        if "command" in entry:
            entry["command"] = ""
        if "args" in entry:
            entry["args"] = []

    return entry


def has_explicit_transcription_service_url() -> bool:
    """Return True when ``DALTON_TRANSCRIPTION_SERVICE_URL`` is explicitly configured."""
    explicit = os.getenv("DALTON_TRANSCRIPTION_SERVICE_URL", "").strip()
    return bool(explicit and not (explicit.startswith("${") and explicit.endswith("}")))


def _raw_explicit_research_host_url(environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    for key in ("DALTON_RESEARCH_HOST_URL", "DALTON_RESEARCH_HOST_BASE_URL"):
        val = str(env.get(key) or "").strip()
        if val and not (val.startswith("${") and val.endswith("}")):
            return val
    return ""


def has_explicit_research_host_url(environ: Mapping[str, str] | None = None) -> bool:
    """Return True when ``DALTON_RESEARCH_HOST_URL`` (or alias ``DALTON_RESEARCH_HOST_BASE_URL``) is explicitly configured."""
    return bool(_raw_explicit_research_host_url(environ))


def _raw_explicit_host_runner_url(environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    val = str(env.get("DALTON_HOST_RUNNER_URL") or "").strip()
    if val and not (val.startswith("${") and val.endswith("}")):
        return val
    return ""


def has_explicit_host_runner_url(environ: Mapping[str, str] | None = None) -> bool:
    """Return True when ``DALTON_HOST_RUNNER_URL`` is explicitly configured."""
    return bool(_raw_explicit_host_runner_url(environ))


def resolve_connector_env_defaults(
    profile: DeploymentProfile | None = None,
) -> dict[str, str]:
    """Return deployment-profile default service URLs for split connector services.

    - ``DeploymentProfile.CORE``: standalone Compose service DNS names on ``core_internal`` / ``sandbox-net``,
      and empty ``DALTON_DISCORD_HISTORY_MCP_URL`` (opt-in via explicit ``.env`` URL).
    - ``DeploymentProfile.EVERFLOW``: keeps legacy bridge defaults until explicit cutover sets
      ``DALTON_TRANSCRIPTION_SERVICE_URL`` / ``DALTON_RESEARCH_HOST_URL`` in ``.env`` (never hardcodes
      ``:8951`` in Everflow), and defaults ``DALTON_DISCORD_HISTORY_MCP_URL`` to ``""`` (opt-in via
      explicit ``.env`` URL once channel gateway ``/mcp/discord-history`` is deployed and verified).
    """
    active = resolve_profile() if profile is None else profile
    if active is DeploymentProfile.CORE:
        return {
            "DALTON_TRANSCRIPTION_SERVICE_URL": "http://transcription:8965",
            "DALTON_RESEARCH_HOST_URL": "http://research-host:8951",
            "DALTON_RESEARCH_HOST_BASE_URL": "http://research-host:8951",
            "DALTON_DISCORD_HISTORY_MCP_URL": "",
        }
    return {
        "DALTON_TRANSCRIPTION_SERVICE_URL": "http://host.docker.internal:8960",
        "DALTON_DISCORD_HISTORY_MCP_URL": "",
    }


def is_valid_http_url(raw_url: str | None) -> bool:
    """Return True iff ``raw_url`` is a non-empty ``http://`` or ``https://`` URL with a hostname."""
    from urllib.parse import urlparse

    cleaned = str(raw_url or "").strip()
    if not cleaned or (cleaned.startswith("${") and cleaned.endswith("}")):
        return False
    parsed = urlparse(cleaned)
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.hostname)


def get_dalton_discord_history_mcp_url(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Return effective ``DALTON_DISCORD_HISTORY_MCP_URL`` merged with profile defaults.

    - Explicit ``DALTON_DISCORD_HISTORY_MCP_URL`` in env wins (trimmed); setting it
      explicitly to ``""`` disables the connector.
    - Never falls back to deprecated ``DALTON_DISCORD_BRIDGE_MCP_URL``.
    - If unset: defaults to ``""`` in both Everflow and Standalone Core (explicit opt-in).
    """
    env = os.environ if environ is None else environ
    if "DALTON_DISCORD_HISTORY_MCP_URL" in env:
        explicit = str(env.get("DALTON_DISCORD_HISTORY_MCP_URL") or "").strip()
        if not explicit:
            return ""
        if not (explicit.startswith("${") and explicit.endswith("}")):
            return explicit
    active = (
        resolve_profile(
            app_env=env.get("APP_ENV", "") if environ is not None else None,
            dalton_profile=env.get("DALTON_PROFILE", "") if environ is not None else None,
        )
        if profile is None
        else profile
    )
    return resolve_connector_env_defaults(active).get("DALTON_DISCORD_HISTORY_MCP_URL", "")


def get_dalton_discord_bridge_mcp_url(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Backward-compatible alias for :func:`get_dalton_discord_history_mcp_url`."""
    return get_dalton_discord_history_mcp_url(profile=profile, environ=environ)


def get_dalton_research_host_base_url(host: str | None = None) -> str:
    """Return ``dalton-research-host`` base URL, or ``""`` when disabled or unconfigured in Everflow."""
    from urllib.parse import urlparse, urlunparse
    from src.dalton.capabilities import (
        CapabilityId,
        has_any_research_connector_capability,
        has_capability,
    )

    if not (
        has_any_research_connector_capability()
        or has_capability(CapabilityId.FUND_AUTOMATIONS)
    ):
        return ""
    profile = resolve_profile()
    in_docker = os.path.exists("/.dockerenv")
    raw_url = _raw_explicit_research_host_url()
    if raw_url:
        default_host = host or (HOST_IP if in_docker else "127.0.0.1") or "127.0.0.1"
        expanded = raw_url.replace("{HOST_IP}", default_host).rstrip("/")
        parsed = urlparse(expanded)
        if parsed.scheme and parsed.hostname:
            if host is not None:
                target_host: str | None = host
            elif (
                profile is DeploymentProfile.EVERFLOW
                and in_docker
                and parsed.hostname.lower() in ("127.0.0.1", "localhost", "::1")
            ):
                target_host = HOST_IP or "host.docker.internal"
            else:
                target_host = None
            if target_host:
                host_part = (
                    f"[{target_host}]"
                    if ":" in target_host and not target_host.startswith("[")
                    else target_host
                )
                netloc = f"{host_part}:{parsed.port}" if parsed.port else host_part
                return urlunparse(
                    (parsed.scheme, netloc, parsed.path, parsed.params, parsed.query, parsed.fragment)
                ).rstrip("/")
        return expanded

    if profile is DeploymentProfile.EVERFLOW:
        return ""

    default_url = resolve_connector_env_defaults(profile)["DALTON_RESEARCH_HOST_URL"]
    port = os.getenv("DALTON_RESEARCH_HOST_PORT", "8951").strip() or "8951"
    if host is not None:
        host_part = f"[{host}]" if ":" in host and not host.startswith("[") else host
        return f"http://{host_part}:{port}"
    if port != "8951":
        parsed_def = urlparse(default_url)
        if parsed_def.scheme and parsed_def.hostname:
            return f"{parsed_def.scheme}://{parsed_def.hostname}:{port}"
    return default_url.rstrip("/")


def resolve_fund_automation_internal_target(host: str | None = None) -> tuple[str, str, str]:
    """Return ``(base_url, admin_token, token_header)`` for fund-automation internal routes.

    - Non-Everflow profiles (e.g. ``DeploymentProfile.CORE``) always target
      ``dalton-research-host`` with ``DALTON_RESEARCH_ADMIN_TOKEN`` and
      ``X-Dalton-Research-Admin-Token``.
    - Under ``DeploymentProfile.EVERFLOW``, targets ``dalton-research-host`` when
      ``DALTON_RESEARCH_HOST_URL`` is explicitly configured or
      ``CapabilityId.RESEARCHDATA_BRIDGE`` is disabled.
    - Otherwise (Everflow legacy compatibility while ``RESEARCHDATA_BRIDGE`` is enabled
      and no explicit research host URL is configured): falls back to the legacy bridge
      with ``DALTON_BRIDGE_ADMIN_TOKEN`` and ``X-Dalton-Bridge-Token``.
    """
    from src.dalton.capabilities import CapabilityId, has_capability

    if (
        has_explicit_research_host_url()
        or resolve_profile() is not DeploymentProfile.EVERFLOW
        or not has_capability(CapabilityId.RESEARCHDATA_BRIDGE)
    ):
        return (
            get_dalton_research_host_base_url(host=host).strip().rstrip("/"),
            get_dalton_research_admin_token().strip(),
            "X-Dalton-Research-Admin-Token",
        )
    return (
        get_dalton_bridge_base_url(host=host).strip().rstrip("/"),
        get_dalton_bridge_admin_token().strip(),
        "X-Dalton-Bridge-Token",
    )


def get_dalton_transcription_service_url(host: str | None = None) -> str:
    """Return the transcription service base URL, or ``""`` when transcription capability is off."""
    from urllib.parse import urlparse, urlunparse
    from src.dalton.capabilities import CapabilityId, has_capability

    if not has_capability(CapabilityId.TRANSCRIPTION):
        return ""
    profile = resolve_profile()
    in_docker = os.path.exists("/.dockerenv")
    def _normalize_endpoint_url(
        raw_url: str,
        *,
        default_host: str,
        rewrite_loopback_in_docker: bool,
    ) -> str:
        expanded = raw_url.replace("{HOST_IP}", default_host).rstrip("/")
        parsed = urlparse(expanded)
        if parsed.scheme and parsed.hostname:
            if host is not None:
                target_host = host
            elif (
                rewrite_loopback_in_docker
                and in_docker
                and parsed.hostname.lower() in ("127.0.0.1", "localhost", "::1")
            ):
                target_host = HOST_IP or "host.docker.internal"
            else:
                target_host = None
            if target_host:
                host_part = (
                    f"[{target_host}]"
                    if ":" in target_host and not target_host.startswith("[")
                    else target_host
                )
                netloc = f"{host_part}:{parsed.port}" if parsed.port else host_part
                return urlunparse(
                    (
                        parsed.scheme,
                        netloc,
                        parsed.path,
                        parsed.params,
                        parsed.query,
                        parsed.fragment,
                    )
                ).rstrip("/")
        return expanded

    if has_explicit_transcription_service_url():
        explicit = os.getenv("DALTON_TRANSCRIPTION_SERVICE_URL", "").strip()
        default_host = host or (HOST_IP if in_docker else "127.0.0.1") or "127.0.0.1"
        return _normalize_endpoint_url(
            explicit,
            default_host=default_host,
            rewrite_loopback_in_docker=profile is DeploymentProfile.EVERFLOW,
        )

    if profile is DeploymentProfile.EVERFLOW:
        # Before cutover, follow the exact legacy bridge URL resolution rules
        # (`DALTON_BRIDGE_URL` -> `DALTON_RESEARCHDATA_URL` origin -> `DALTON_BRIDGE_PORT`)
        # so deployments using a custom bridge port keep working without hardcoding `:8960`.
        fallback_host = host or HOST_IP or "host.docker.internal"
        explicit_bridge = os.getenv("DALTON_BRIDGE_URL", "").strip()
        if explicit_bridge and not (
            explicit_bridge.startswith("${") and explicit_bridge.endswith("}")
        ):
            bridge_default_host = (
                host or (HOST_IP if in_docker else "127.0.0.1") or "127.0.0.1"
            )
            return _normalize_endpoint_url(
                explicit_bridge,
                default_host=bridge_default_host,
                rewrite_loopback_in_docker=True,
            )
        raw_rd_url = os.getenv("DALTON_RESEARCHDATA_URL", "").strip()
        if raw_rd_url and not (raw_rd_url.startswith("${") and raw_rd_url.endswith("}")):
            expanded_rd = raw_rd_url.replace("{HOST_IP}", fallback_host)
            origin = _extract_bridge_origin_from_url(expanded_rd, host_override=host)
            if origin:
                return _normalize_endpoint_url(
                    origin,
                    default_host=fallback_host,
                    rewrite_loopback_in_docker=True,
                )

    defaults = resolve_connector_env_defaults(profile)
    default_url = defaults["DALTON_TRANSCRIPTION_SERVICE_URL"]
    if profile is DeploymentProfile.EVERFLOW:
        default_port = "8960"
        port = os.getenv("DALTON_BRIDGE_PORT", default_port).strip() or default_port
    else:
        default_port = "8965"
        port = os.getenv("DALTON_TRANSCRIPTION_PORT", default_port).strip() or default_port
    if host is not None:
        host_part = f"[{host}]" if ":" in host and not host.startswith("[") else host
        return f"http://{host_part}:{port}"
    if profile is DeploymentProfile.EVERFLOW and not in_docker and HOST_IP:
        return f"http://{HOST_IP}:{port}"
    if port != default_port:
        parsed_def = urlparse(default_url)
        if parsed_def.scheme and parsed_def.hostname:
            return f"{parsed_def.scheme}://{parsed_def.hostname}:{port}"
    return default_url.rstrip("/")


def rewrite_loopback_url_for_container(raw_url: str, *, host: str | None = None) -> str:
    """Expand ``{HOST_IP}`` and rewrite loopback hosts to the container's host gateway inside Docker."""
    from urllib.parse import urlparse, urlunparse

    in_docker = os.path.exists("/.dockerenv")
    resolved_host = host or HOST_IP or ("host.docker.internal" if in_docker else "127.0.0.1")
    expanded = str(raw_url or "").strip().replace("{HOST_IP}", resolved_host).rstrip("/")
    if not expanded or host is not None or not in_docker:
        return expanded
    parsed = urlparse(expanded)
    if (
        parsed.scheme
        and parsed.hostname
        and parsed.hostname.lower() in ("127.0.0.1", "localhost", "::1")
    ):
        target_host = HOST_IP or "host.docker.internal"
        host_part = (
            f"[{target_host}]"
            if ":" in target_host and not target_host.startswith("[")
            else target_host
        )
        netloc = f"{host_part}:{parsed.port}" if parsed.port else host_part
        return urlunparse(
            (parsed.scheme, netloc, parsed.path, parsed.params, parsed.query, parsed.fragment)
        ).rstrip("/")
    return expanded


def get_dalton_bridge_base_url(host: str | None = None) -> str:
    """Return the host bridge base URL (e.g. ``http://127.0.0.1:8960``), or ``""`` when bridge capability is off."""
    from src.dalton.capabilities import CapabilityId, has_capability

    if not has_capability(CapabilityId.RESEARCHDATA_BRIDGE):
        return ""
    in_docker = os.path.exists("/.dockerenv")
    resolved_host = host or HOST_IP or ("host.docker.internal" if in_docker else "127.0.0.1")

    explicit = os.getenv("DALTON_BRIDGE_URL", "").strip()
    if explicit:
        return rewrite_loopback_url_for_container(explicit, host=host)
    rd_url = get_dalton_researchdata_url()
    origin = _extract_bridge_origin_from_url(rd_url, host_override=host)
    if origin:
        return rewrite_loopback_url_for_container(origin, host=host)
    port = os.getenv("DALTON_BRIDGE_PORT", "8960").strip() or "8960"
    return f"http://{resolved_host}:{port}"


def get_dalton_host_runner_base_url(host: str | None = None) -> str:
    """Return the host data-task runner base URL, or ``""`` when disabled or unconfigured.

    - Requires ``CapabilityId.DATA_JOBS`` (decoupled from ``RESEARCHDATA_BRIDGE``).
    - Explicit ``DALTON_HOST_RUNNER_URL`` wins (with loopback rewritten for Docker containers
      under ``DeploymentProfile.EVERFLOW``).
    - When unset: ``DeploymentProfile.EVERFLOW`` falls back to ``get_dalton_bridge_base_url()``
      during Batch 5 transition; ``DeploymentProfile.CORE`` has no default and returns ``""``.
    """
    from src.dalton.capabilities import CapabilityId, has_capability

    if not has_capability(CapabilityId.DATA_JOBS):
        return ""
    profile = resolve_profile()
    explicit = _raw_explicit_host_runner_url()
    if explicit:
        if profile is DeploymentProfile.EVERFLOW:
            return rewrite_loopback_url_for_container(explicit, host=host)
        return explicit.rstrip("/")
    if profile is DeploymentProfile.EVERFLOW:
        return get_dalton_bridge_base_url(host=host)
    return ""


def get_dalton_channel_gateway_url(host: str | None = None) -> str:
    """Return the Dalton channel gateway base URL, or ``""`` when channel gateway capability is off.

    ``dalton-channel-gateway`` binds host loopback (``127.0.0.1:8962`` by default), so a
    backend container whose ``.env`` sets ``CHANNEL_GATEWAY_URL=http://127.0.0.1:8962``
    reaches the host service through ``HOST_IP`` (``host.docker.internal``).
    """
    from urllib.parse import urlparse, urlunparse
    from src.dalton.capabilities import CapabilityId, has_capability

    if not has_capability(CapabilityId.CHANNEL_GATEWAY):
        return ""
    in_docker = os.path.exists("/.dockerenv")
    default_host = host or (HOST_IP if in_docker else "127.0.0.1") or "127.0.0.1"
    explicit = os.getenv("CHANNEL_GATEWAY_URL", "").strip()
    if explicit:
        expanded = explicit.replace("{HOST_IP}", default_host).rstrip("/")
        parsed = urlparse(expanded)
        if parsed.scheme and parsed.hostname:
            if host is not None:
                target_host = host
            elif in_docker and parsed.hostname.lower() in ("127.0.0.1", "localhost", "::1"):
                target_host = HOST_IP or "host.docker.internal"
            else:
                target_host = None
            if target_host:
                host_part = f"[{target_host}]" if ":" in target_host and not target_host.startswith("[") else target_host
                netloc = f"{host_part}:{parsed.port}" if parsed.port else host_part
                return urlunparse(
                    (parsed.scheme, netloc, parsed.path, parsed.params, parsed.query, parsed.fragment)
                ).rstrip("/")
        return expanded
    port = os.getenv("GATEWAY_PORT", "8962").strip() or "8962"
    return f"http://{default_host}:{port}"


def get_feishu_doc_grant_chat_id() -> str:
    """Return ``DALTON_FEISHU_DOC_GRANT_CHAT_ID`` (a Feishu ``oc_`` chat id).

    Empty means ``doc/create`` does not grant access to a default chat. A value
    may be the bare chat id or ``feishu:chat:<id>``; the returned string is the
    bare id. The id is never hardcoded.
    """
    raw = os.getenv("DALTON_FEISHU_DOC_GRANT_CHAT_ID", "").strip()
    if raw.lower().startswith("feishu:chat:"):
        raw = raw.split(":", 2)[-1].strip()
    return raw


FEISHU_SEND_CARD_TIMEOUT_S: float = 15.0


def get_feishu_send_card_timeout_s() -> float:
    """Return the Feishu card subprocess timeout in seconds from ``FEISHU_SEND_CARD_TIMEOUT_S`` (default 15s)."""
    raw = os.getenv("FEISHU_SEND_CARD_TIMEOUT_S", "").strip()
    if raw:
        try:
            return max(1.0, float(raw))
        except ValueError:
            pass
    return max(1.0, float(FEISHU_SEND_CARD_TIMEOUT_S))


def get_notify_http_timeout_s() -> float:
    """Return the dispatch-to-bridge HTTP timeout (``FEISHU_SEND_CARD_TIMEOUT_S + 5``)."""
    return get_feishu_send_card_timeout_s() + 5.0


def get_dalton_frontend_url() -> str:
    """Return configured public frontend URL (``PUBLIC_APP_URL`` / ``DALTON_FRONTEND_URL``), or empty string if unconfigured.

    Never falls back to ``SERVER_BASE_URL`` (the backend API origin), and ignores
    any value that merely duplicates ``SERVER_BASE_URL``.
    """
    server_base = os.getenv("SERVER_BASE_URL", "").strip().rstrip("/")
    for key in ("DALTON_FRONTEND_URL", "PUBLIC_APP_URL", "FRONTEND_URL"):
        val = os.getenv(key, "").strip().rstrip("/")
        if val and (not server_base or val != server_base):
            return val
    return ""


def get_dalton_public_app_url() -> str:
    """Return configured public web origin (``DALTON_FRONTEND_URL`` / ``PUBLIC_APP_URL`` / ``FRONTEND_URL``).

    Unlike ``get_dalton_frontend_url()``, accepts a configured public URL even
    when it equals ``SERVER_BASE_URL`` (the single-origin Caddy edge layout used
    by Standalone Core deployments). Only ``http://`` and ``https://`` origins
    are returned; returns empty string if unconfigured.
    """
    for key in ("DALTON_FRONTEND_URL", "PUBLIC_APP_URL", "FRONTEND_URL"):
        val = os.getenv(key, "").strip().rstrip("/")
        if val.startswith(("http://", "https://")):
            return val
    return ""


def get_sec_user_agent() -> str:
    """Return ``SEC_USER_AGENT`` / ``EDGAR_IDENTITY`` from env, or a neutral placeholder."""
    return resolve_sec_user_agent()[0]


def parse_home_workspace_aliases(raw: str | None) -> dict[str, str]:
    """Parse ``DALTON_HOME_WORKSPACE_ALIASES`` (``user_id:workspace_id[,user_id:workspace_id]``).

    Malformed entries are logged at WARNING and ignored without raising.
    Valid workspace UUIDs are normalized to canonical lowercase strings.
    """
    if not raw or not raw.strip():
        return {}
    aliases: dict[str, str] = {}
    for entry in raw.split(","):
        item = entry.strip()
        if not item:
            continue
        parts = item.split(":")
        if len(parts) != 2:
            logger.warning(
                "Ignoring malformed DALTON_HOME_WORKSPACE_ALIASES entry %r: expected 'user_id:workspace_id'",
                item,
            )
            continue
        uid, wid = parts[0].strip(), parts[1].strip()
        if not uid or not wid:
            logger.warning(
                "Ignoring malformed DALTON_HOME_WORKSPACE_ALIASES entry %r: empty user_id or workspace_id",
                item,
            )
            continue
        try:
            normalized_wid = str(uuid.UUID(wid))
        except ValueError:
            logger.warning(
                "Ignoring malformed DALTON_HOME_WORKSPACE_ALIASES entry %r: invalid workspace_id UUID %r",
                item,
                wid,
            )
            continue
        aliases[uid] = normalized_wid
    return aliases


@lru_cache(maxsize=8)
def _cached_home_workspace_aliases(raw: str) -> dict[str, str]:
    return parse_home_workspace_aliases(raw)


def get_home_workspace_aliases() -> dict[str, str]:
    """Return cached ``{user_id: workspace_id}`` map from ``DALTON_HOME_WORKSPACE_ALIASES``."""
    raw = os.getenv("DALTON_HOME_WORKSPACE_ALIASES", "")
    return _cached_home_workspace_aliases(raw)


get_home_workspace_aliases.cache_clear = _cached_home_workspace_aliases.cache_clear  # type: ignore[attr-defined]


def get_home_workspace_alias(user_id: str) -> str | None:
    """Return the aliased Home ``workspace_id`` for ``user_id`` if configured, else ``None``."""
    if not user_id:
        return None
    return get_home_workspace_aliases().get(user_id)


HOME_WORKSPACE_ALIASES: dict[str, str] = get_home_workspace_aliases()

def get_dalton_audit_cache_hmac_key() -> bytes | None:
    """Derive the HMAC-SHA256 signing key for `.audit.md` cache blocks solely from ``DALTON_AUDIT_CACHE_KEY``."""
    seed = os.getenv("DALTON_AUDIT_CACHE_KEY", "").strip()
    if not seed:
        return None
    return hmac.new(seed.encode("utf-8"), b"dalton-audit-cache-v1", hashlib.sha256).digest()


_EPHEMERAL_WORKFLOW_DECISION_KEY: bytes = secrets.token_bytes(32)


def get_dalton_workflow_decision_hmac_key() -> bytes:
    """Derive the server-only HMAC-SHA256 key for signing workflow launch decisions.

    Uses a deployment server secret (never exposed to sandboxes) when configured so
    signatures survive process restarts and multi-worker routing, falling back to a
    process-ephemeral 32-byte key in local/test runs without env secrets.
    """
    for env_name in (
        "JWT_SIGNING_SECRET",
        "DALTON_AUDIT_CACHE_KEY",
        "SUPABASE_SECRET_KEY",
        "DALTON_RESEARCH_HOST_ADMIN_TOKEN",
    ):
        seed = os.getenv(env_name, "").strip()
        if seed:
            return hmac.new(
                seed.encode("utf-8"),
                b"dalton-workflow-decision-v1",
                hashlib.sha256,
            ).digest()
    return hmac.new(
        _EPHEMERAL_WORKFLOW_DECISION_KEY,
        b"dalton-workflow-decision-v1",
        hashlib.sha256,
    ).digest()


DEFAULT_INVITE_EMAIL_DOMAIN = "team.dalton.local"


def get_dalton_invite_email_domain() -> str:
    """Return ``DALTON_INVITE_EMAIL_DOMAIN`` (lowercase, default ``team.dalton.local``)."""
    raw = os.getenv("DALTON_INVITE_EMAIL_DOMAIN", "").strip().lower().lstrip("@")
    return raw or DEFAULT_INVITE_EMAIL_DOMAIN


def get_supabase_secret_key() -> str:
    """Return ``SUPABASE_SECRET_KEY`` for Supabase Admin API calls (never logged)."""
    return os.getenv("SUPABASE_SECRET_KEY", "").strip()


def get_supabase_url() -> str:
    """Return ``SUPABASE_URL`` without trailing slash."""
    env_url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    if env_url:
        return env_url
    from src.config import settings as app_settings

    return (getattr(app_settings, "SUPABASE_URL", None) or "").strip().rstrip("/")


def get_public_cookie_domain() -> str:
    """Return configured public cookie parent domain from ``VITE_COOKIE_DOMAIN`` (empty = host-only)."""
    raw = os.getenv("VITE_COOKIE_DOMAIN", "").strip()
    if not raw or any(ch.isspace() or ch in ";," or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return ""
    return raw


def get_public_contact_emails() -> list[str]:
    """Return configured public support contact email addresses from ``VITE_CONTACT_EMAILS``."""
    raw = os.getenv("VITE_CONTACT_EMAILS", "")
    if not raw.strip():
        return []
    emails: list[str] = []
    for item in raw.split(","):
        trimmed = item.strip()
        if trimmed and not any(ch in "\r\n\t" or ord(ch) < 32 or ord(ch) == 127 for ch in trimmed):
            emails.append(trimmed)
    return emails


def get_public_privacy_url() -> str:
    """Return configured public privacy policy URL from ``VITE_PRIVACY_URL``."""
    from urllib.parse import urlsplit

    raw = os.getenv("VITE_PRIVACY_URL", "").strip()
    if not raw or any(ch in "\r\n\t" or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return ""
    if raw.startswith("/"):
        # "//host" and "/\\host" both leave the site in a browser.
        return "" if raw[1:2] in ("/", "\\") else raw
    try:
        parsed = urlsplit(raw)
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname
        _ = parsed.port
    except Exception:
        return ""
    if (
        scheme not in ("http", "https")
        or not hostname
        or any(ch.isspace() for ch in hostname)
        or parsed.username is not None
        or parsed.password is not None
    ):
        return ""
    return raw


DEFAULT_TRUSTED_PROXIES: tuple[str, ...] = ("127.0.0.1", "::1")


def get_dalton_trusted_proxies() -> tuple[str, ...]:
    """Return configured trusted reverse-proxy IPs/CIDRs from ``DALTON_TRUSTED_PROXIES`` (default ``127.0.0.1,::1``)."""
    raw = os.getenv("DALTON_TRUSTED_PROXIES")
    if raw is None or not raw.strip():
        return DEFAULT_TRUSTED_PROXIES
    parsed = tuple(item.strip() for item in raw.split(",") if item.strip())
    return parsed if parsed else DEFAULT_TRUSTED_PROXIES


def _positive_float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return float(default)
    try:
        parsed = float(raw.strip())
    except ValueError:
        logger.warning("Ignoring invalid %s=%r; using %s", name, raw, default)
        return float(default)
    if parsed <= 0:
        logger.warning("Ignoring non-positive %s=%r; using %s", name, raw, default)
        return float(default)
    return parsed


def get_chat_upload_part_idle_timeout_s() -> float:
    """Per-chunk body-read idle deadline in seconds for chat multipart part uploads."""
    cfg = get_dalton_config()
    return _positive_float_env(
        "DALTON_CHAT_UPLOAD_PART_IDLE_TIMEOUT_S",
        cfg.chat_uploads.part_read_idle_timeout_s,
    )


def get_chat_upload_part_total_timeout_s() -> float:
    """Total wall-clock body-read deadline in seconds for one chat upload part."""
    cfg = get_dalton_config()
    return _positive_float_env(
        "DALTON_CHAT_UPLOAD_PART_TOTAL_TIMEOUT_S",
        cfg.chat_uploads.part_read_total_timeout_s,
    )


def is_chat_upload_cleanup_enabled() -> bool:
    """Whether the periodic ``dalton_chat_file_uploads`` cleanup loop should run."""
    cfg = get_dalton_config()
    if not cfg.enabled or not cfg.chat_uploads.cleanup_enabled:
        return False
    raw = os.getenv("DALTON_CHAT_UPLOAD_CLEANUP_ENABLED")
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in ("0", "false", "no", "off")


def get_stop_backup_attach_timeout_s() -> float:
    """Timeout in seconds for temporary sandbox attach during stop-time backup."""
    cfg = get_dalton_config()
    return _positive_float_env(
        "DALTON_STOP_BACKUP_ATTACH_TIMEOUT_S",
        cfg.stop_backup_attach_timeout_s,
    )


def get_stop_backup_total_timeout_s() -> float:
    """Shared wall-clock deadline in seconds for one whole stop-time backup round."""
    cfg = get_dalton_config()
    return _positive_float_env(
        "DALTON_STOP_BACKUP_TOTAL_TIMEOUT_S",
        cfg.stop_backup_total_timeout_s,
    )


def get_stop_backup_close_timeout_s() -> float:
    """Independent short timeout in seconds for closing temporary stop-backup clients."""
    cfg = get_dalton_config()
    return _positive_float_env(
        "DALTON_STOP_BACKUP_CLOSE_TIMEOUT_S",
        cfg.stop_backup_close_timeout_s,
    )


def _parse_bool_env_optional(env_var: str) -> bool | None:
    """Return explicit True/False from ``env_var``, or None when unset/blank/unrecognized."""
    raw = os.getenv(env_var)
    if raw is None or not raw.strip():
        return None
    cleaned = raw.strip().lower()
    if cleaned in FALSY_ENV_VALUES:
        return False
    if parse_env_bool(cleaned):
        return True
    return None


def _parse_bool_env_or_section_yaml(
    env_var: str, section: str, yaml_key: str, default: bool = True
) -> bool:
    """Resolve a runtime switch from ``env_var`` -> merged YAML ``<section>.<yaml_key>`` -> ``default``.

    Kept outside ``DaltonConfig`` so ``DaltonConfig.model_dump()`` stays byte-identical
    for Everflow parity snapshots while honoring both ``dalton.yaml`` and ``dalton.core.yaml``.
    """
    explicit = _parse_bool_env_optional(env_var)
    if explicit is not None:
        return explicit
    raw_yaml = _load_profile_dalton_raw(resolve_profile())
    section_cfg = raw_yaml.get(section)
    if isinstance(section_cfg, Mapping) and isinstance(section_cfg.get(yaml_key), bool):
        return bool(section_cfg[yaml_key])
    return bool(default)


def _parse_bool_env_or_channels_yaml(env_var: str, yaml_key: str, default: bool = True) -> bool:
    """Resolve a channel runtime switch from ``env_var`` -> merged YAML ``channels.<yaml_key>`` -> ``default``."""
    return _parse_bool_env_or_section_yaml(env_var, "channels", yaml_key, default=default)


def _parse_bool_env(env_var: str, *, default: bool = True) -> bool:
    """Resolve a boolean switch from ``env_var`` -> ``default`` (unset/blank/unrecognized -> ``default``)."""
    explicit = _parse_bool_env_optional(env_var)
    return bool(default) if explicit is None else explicit


def is_channel_interactive_actions_enabled() -> bool:
    """Native channel buttons (``DALTON_CHANNEL_INTERACTIVE_ACTIONS_ENABLED``, default on)."""
    return _parse_bool_env("DALTON_CHANNEL_INTERACTIVE_ACTIONS_ENABLED", default=True)


def is_channel_interrupt_ledger_enabled() -> bool:
    """Channel interrupt-resume ledger (``DALTON_CHANNEL_INTERRUPT_LEDGER_ENABLED``, default on)."""
    return _parse_bool_env("DALTON_CHANNEL_INTERRUPT_LEDGER_ENABLED", default=True)


def is_channel_bt2_link_recovery_enabled() -> bool:
    """Deliverable-link crash recovery enrolment (``DALTON_CHANNEL_BT2_LINK_RECOVERY_ENABLED``, default on)."""
    return _parse_bool_env("DALTON_CHANNEL_BT2_LINK_RECOVERY_ENABLED", default=True)


def is_redis_diagnostics_enabled() -> bool:
    """Runtime switch for Redis write-timeout diagnostics & sampling (``DALTON_REDIS_DIAG_ENABLED``).

    Defaults to ``True``; disable via ``DALTON_REDIS_DIAG_ENABLED=0`` or YAML
    ``observability.redis_diagnostics_enabled: false``.
    """
    return _parse_bool_env_or_section_yaml(
        "DALTON_REDIS_DIAG_ENABLED", "observability", "redis_diagnostics_enabled", default=True
    )


BUNDLED_DEFAULT_MODEL_TEMPLATE_RELPATH = (
    "plugins/dalton/skills/dalton-model/assets/default_model_template.xlsx"
)
WORKSPACE_CUSTOM_MODEL_TEMPLATE_RELPATH = (
    ".agents/modeling_cache/custom_default_template.xlsx"
)


def get_dalton_model_default_template_path() -> str:
    """Return optional custom default model template path from ``DALTON_MODEL_DEFAULT_TEMPLATE_PATH``.

    Returns empty string when unset; profile-neutral (uses ``resolve_profile()``) and never
    hardcodes any Everflow-private path.
    """
    _ = resolve_profile()
    return os.getenv("DALTON_MODEL_DEFAULT_TEMPLATE_PATH", "").strip()


def resolve_default_model_template_path() -> Path:
    """Resolve active default model template path: configured override if set, else bundled asset."""
    configured = get_dalton_model_default_template_path()
    if configured:
        return Path(configured).expanduser()
    return REPO_ROOT / BUNDLED_DEFAULT_MODEL_TEMPLATE_RELPATH


def is_automation_capacity_retry_enabled() -> bool:
    """Switch for DB-backed automation capacity backoff retry (``DALTON_AUTOMATION_CAPACITY_RETRY``).

    Defaults to ``True`` (production fix for writer-pool / quota burst exhaustion);
    disable via ``DALTON_AUTOMATION_CAPACITY_RETRY=0`` or YAML
    ``autonomy.capacity_retry_enabled: false``.
    """
    return _parse_bool_env_or_section_yaml(
        "DALTON_AUTOMATION_CAPACITY_RETRY",
        "autonomy",
        "capacity_retry_enabled",
        default=True,
    )


def get_redis_diag_ops_dir() -> Path:
    """Return directory for per-worker/server Redis diagnostics JSON files (default ``var/dalton/ops``)."""
    raw = os.getenv("DALTON_REDIS_DIAG_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return REPO_ROOT / "var" / "dalton" / "ops"


def get_monitor_multi_binding_publish_mode() -> Literal["per_panel", "all_or_nothing"]:
    """Return multi-panel data-job cut strategy: ``'per_panel'`` (default) or ``'all_or_nothing'``."""
    raw = os.getenv("DALTON_MONITOR_MULTI_BINDING_PUBLISH_MODE")
    if raw is not None and raw.strip():
        cleaned = raw.strip().lower()
        if cleaned in ("per_panel", "all_or_nothing"):
            return cleaned  # type: ignore[return-value]
        logger.warning(
            "Ignoring invalid DALTON_MONITOR_MULTI_BINDING_PUBLISH_MODE=%r; using 'per_panel'",
            raw,
        )
    raw_yaml = _load_profile_dalton_raw(resolve_profile())
    mon_cfg = raw_yaml.get("monitors")
    if isinstance(mon_cfg, Mapping):
        val = str(mon_cfg.get("multi_binding_publish_mode") or "").strip().lower()
        if val in ("per_panel", "all_or_nothing"):
            return val  # type: ignore[return-value]
    return "per_panel"


def is_failure_notice_enabled() -> bool:
    """Switch for durable failure-notice receipt ledger and dispatch (``DALTON_FAILURE_NOTICE_ENABLED``).

    Defaults to ``False``; enable via ``DALTON_FAILURE_NOTICE_ENABLED=1`` or YAML
    ``notify.failure_notice_enabled: true``.
    """
    return _parse_bool_env_or_section_yaml(
        "DALTON_FAILURE_NOTICE_ENABLED",
        "notify",
        "failure_notice_enabled",
        default=False,
    )


def is_unattended_cash_fallback_enabled() -> bool:
    """Switch for unattended-turn cash model fallback (default ``False``).

    Reads ``DALTON_UNATTENDED_CASH_FALLBACK_ENABLED`` -> YAML
    ``autonomy.unattended_cash_fallback_enabled`` -> ``False``.
    """
    return _parse_bool_env_or_section_yaml(
        "DALTON_UNATTENDED_CASH_FALLBACK_ENABLED",
        "autonomy",
        "unattended_cash_fallback_enabled",
        default=False,
    )


def get_unattended_cash_fallback_models() -> list[str]:
    """Return configured ordered unattended cash fallback models from ``dalton.yaml`` / ``dalton.core.yaml``."""
    raw = getattr(get_dalton_config().autonomy, "unattended_cash_fallback_models", None) or ()
    seen: set[str] = set()
    ordered: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        model = item.strip()
        if model and model not in seen:
            seen.add(model)
            ordered.append(model)
    return ordered


def is_channel_quota_fallback_enabled(*, platform: str | None = None) -> bool:
    """Switch for single-turn ``$0`` subscription quota fallback on channel human chat turns.

    Requires ``CapabilityId.CHANNEL_GATEWAY`` (and the specific channel capability when
    ``platform`` is provided). Reads ``DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED`` -> YAML
    ``channels.quota_fallback_enabled`` -> profile default (``True`` on
    ``DeploymentProfile.EVERFLOW``, ``False`` on ``DeploymentProfile.CORE``).
    """
    from src.dalton.capabilities import CapabilityId, has_capability

    if not has_capability(CapabilityId.CHANNEL_GATEWAY):
        return False
    if platform is not None:
        plat_cap = {
            "feishu": CapabilityId.CHANNEL_FEISHU,
            "weixin": CapabilityId.CHANNEL_WEIXIN,
            "discord": CapabilityId.CHANNEL_DISCORD,
        }.get(str(platform).strip().lower())
        if plat_cap is not None and not has_capability(plat_cap):
            return False
    default_val = resolve_profile() is DeploymentProfile.EVERFLOW
    return _parse_bool_env_or_channels_yaml(
        "DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED",
        "quota_fallback_enabled",
        default=default_val,
    )



# ---------------------------------------------------------------------------
# Readers moved here from feature modules; each keeps the module's previous
# default, clamping and type.
# ---------------------------------------------------------------------------


def _env_stripped(name: str) -> str:
    return (os.getenv(name) or "").strip()


def get_asr_storage_env() -> dict[str, str]:
    """Trimmed ``DALTON_ASR_STORAGE_*`` values, ``""`` when unset; callers apply defaults."""
    return {
        "endpoint_url": _env_stripped("DALTON_ASR_STORAGE_ENDPOINT_URL"),
        "s3_public_endpoint": _env_stripped("DALTON_TRANSCRIPTION_S3_PUBLIC_ENDPOINT"),
        "signing_endpoint_url": _env_stripped("DALTON_ASR_STORAGE_SIGNING_ENDPOINT_URL"),
        "bucket_name": _env_stripped("DALTON_ASR_STORAGE_BUCKET_NAME"),
        "access_key_id": _env_stripped("DALTON_ASR_STORAGE_ACCESS_KEY_ID"),
        "secret_access_key": _env_stripped("DALTON_ASR_STORAGE_SECRET_ACCESS_KEY"),
        "region": _env_stripped("DALTON_ASR_STORAGE_REGION"),
        "addressing_style": _env_stripped("DALTON_ASR_STORAGE_ADDRESSING_STYLE"),
        "key_prefix": _env_stripped("DALTON_ASR_STORAGE_KEY_PREFIX"),
        "public_url_base": _env_stripped("DALTON_ASR_STORAGE_PUBLIC_URL_BASE"),
    }


def get_chat_upload_storage_env() -> dict[str, str]:
    """Trimmed ``DALTON_CHAT_UPLOAD_STORAGE_*`` values, ``""`` when unset; callers apply defaults."""
    return {
        "endpoint_url": _env_stripped("DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL"),
        "signing_endpoint_url": _env_stripped("DALTON_CHAT_UPLOAD_STORAGE_SIGNING_ENDPOINT_URL"),
        "bucket_name": _env_stripped("DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME"),
        "access_key_id": _env_stripped("DALTON_CHAT_UPLOAD_STORAGE_ACCESS_KEY_ID"),
        "secret_access_key": _env_stripped("DALTON_CHAT_UPLOAD_STORAGE_SECRET_ACCESS_KEY"),
        "region": _env_stripped("DALTON_CHAT_UPLOAD_STORAGE_REGION"),
        "addressing_style": _env_stripped("DALTON_CHAT_UPLOAD_STORAGE_ADDRESSING_STYLE"),
        "key_prefix": _env_stripped("DALTON_CHAT_UPLOAD_STORAGE_KEY_PREFIX"),
        "public_url_base": _env_stripped("DALTON_CHAT_UPLOAD_STORAGE_PUBLIC_URL_BASE"),
    }


def get_storage_object_acl_env_mode() -> Literal["auto", "on", "off"]:
    """Object ACL policy from env: ``DALTON_STORAGE_OBJECT_ACL=auto|on|off`` (default ``auto``).

    Legacy ``DALTON_STORAGE_DISABLE_OBJECT_ACL`` / ``STORAGE_DISABLE_OBJECT_ACL`` act as ``off``.
    """
    for env_name in ("DALTON_STORAGE_DISABLE_OBJECT_ACL", "STORAGE_DISABLE_OBJECT_ACL"):
        if parse_env_bool(os.getenv(env_name)):
            return "off"
    mode = (os.getenv("DALTON_STORAGE_OBJECT_ACL") or "auto").strip().lower()
    if mode in ("off", "0", "false", "no"):
        return "off"
    if parse_env_bool(mode):
        return "on"
    return "auto"


def get_dalton_media_signing_secret() -> str:
    """Return ``DALTON_MEDIA_SIGNING_SECRET`` (trimmed, empty if unset)."""
    return _env_stripped("DALTON_MEDIA_SIGNING_SECRET")


def get_dalton_chat_upload_signing_secret() -> str:
    """Return ``DALTON_CHAT_UPLOAD_SIGNING_SECRET`` (trimmed, empty if unset)."""
    return _env_stripped("DALTON_CHAT_UPLOAD_SIGNING_SECRET")


def get_dalton_trusted_app_origins() -> list[str]:
    """Raw comma-separated items of ``DALTON_TRUSTED_APP_ORIGINS``; callers trim and normalize."""
    return os.getenv("DALTON_TRUSTED_APP_ORIGINS", "").split(",")


def is_ws_query_token_allowed() -> bool:
    """True only when ``DALTON_WS_ALLOW_QUERY_TOKEN`` is explicitly enabled (default False)."""
    return parse_env_bool(os.getenv("DALTON_WS_ALLOW_QUERY_TOKEN"))


MAX_SESSION_RECHECK_SECONDS = 30.0
DEFAULT_WS_SESSION_RECHECK_SECONDS = 30.0
DEFAULT_SSE_SESSION_RECHECK_SECONDS = 30.0


def get_ws_session_recheck_seconds() -> float:
    """``DALTON_WS_SESSION_RECHECK_SECONDS`` clamped to 1..30 (default 30)."""
    raw = os.getenv("DALTON_WS_SESSION_RECHECK_SECONDS", "").strip()
    if raw:
        try:
            return min(MAX_SESSION_RECHECK_SECONDS, max(1.0, float(raw)))
        except ValueError:
            pass
    return DEFAULT_WS_SESSION_RECHECK_SECONDS


def get_sse_session_recheck_seconds() -> float:
    """``DALTON_SSE_SESSION_RECHECK_SECONDS`` clamped to 0.05..30 (default 30)."""
    raw = os.getenv("DALTON_SSE_SESSION_RECHECK_SECONDS", "").strip()
    if raw:
        try:
            return min(MAX_SESSION_RECHECK_SECONDS, max(0.05, float(raw)))
        except ValueError:
            pass
    return DEFAULT_SSE_SESSION_RECHECK_SECONDS


DEFAULT_REFRESH_SESSION_TTL_DAYS = 14
DEFAULT_REFRESH_CONCURRENT_GRACE_SECONDS = 10


def get_refresh_session_ttl_seconds() -> int:
    """Refresh session TTL in seconds from ``DALTON_LOCAL_SESSION_TTL_DAYS`` (clamped to 1..90 days)."""
    raw = os.getenv("DALTON_LOCAL_SESSION_TTL_DAYS", "").strip()
    days = DEFAULT_REFRESH_SESSION_TTL_DAYS
    if raw:
        try:
            days = max(1, min(90, int(raw)))
        except ValueError:
            days = DEFAULT_REFRESH_SESSION_TTL_DAYS
    return days * 24 * 60 * 60


def get_refresh_concurrent_grace_seconds() -> int:
    """Grace window (seconds) where a just-rotated refresh token is treated as concurrent refresh (HTTP 409)."""
    raw = os.getenv("DALTON_REFRESH_GRACE_SECONDS", "").strip()
    if raw:
        try:
            return max(0, min(60, int(raw)))
        except ValueError:
            pass
    return DEFAULT_REFRESH_CONCURRENT_GRACE_SECONDS


def get_mcp_public_url_override() -> str:
    """Return ``DALTON_PUBLIC_URL`` (trimmed, empty if unset)."""
    return os.getenv("DALTON_PUBLIC_URL", "").strip()


def get_mcp_allowed_redirect_uris_raw() -> str:
    """Return ``DALTON_MCP_ALLOWED_REDIRECT_URIS`` (trimmed, empty if unset)."""
    return os.getenv("DALTON_MCP_ALLOWED_REDIRECT_URIS", "").strip()


def get_mcp_oauth_private_key_pem() -> str:
    """Return ``DALTON_MCP_OAUTH_PRIVATE_KEY_PEM`` (trimmed, empty if unset)."""
    return os.getenv("DALTON_MCP_OAUTH_PRIVATE_KEY_PEM", "").strip()


def get_mcp_oauth_prev_public_key_pem() -> str:
    """Return ``DALTON_MCP_OAUTH_PREV_PUBLIC_KEY_PEM`` (trimmed, empty if unset)."""
    return os.getenv("DALTON_MCP_OAUTH_PREV_PUBLIC_KEY_PEM", "").strip()


def is_ops_jobs_via_bridge_enabled() -> bool:
    """Return True when the ``DALTON_OPS_JOBS_VIA_BRIDGE`` rollback switch is enabled."""
    return parse_env_bool(os.getenv("DALTON_OPS_JOBS_VIA_BRIDGE"))


def get_ops_status_file_override() -> str:
    """Return ``DALTON_OPS_STATUS_FILE`` (trimmed, empty if unset)."""
    return os.getenv("DALTON_OPS_STATUS_FILE", "").strip()


DEFAULT_OPS_STATUS_MAX_AGE_SECONDS = 300


def get_ops_status_max_age_seconds() -> int:
    """Maximum allowed age (seconds) for ``ops_jobs_status.json`` (``DALTON_OPS_STATUS_MAX_AGE_SECONDS``, >= 1)."""
    raw = os.getenv("DALTON_OPS_STATUS_MAX_AGE_SECONDS", "").strip()
    if raw:
        try:
            parsed = int(raw)
            if parsed >= 1:
                return parsed
        except ValueError:
            pass
        logger.warning(
            "[DALTON_SYSTEM_JOBS] Ignoring invalid DALTON_OPS_STATUS_MAX_AGE_SECONDS=%r; using %ds",
            raw,
            DEFAULT_OPS_STATUS_MAX_AGE_SECONDS,
        )
    return DEFAULT_OPS_STATUS_MAX_AGE_SECONDS


def is_transcription_reconcile_env_enabled() -> bool:
    """``DALTON_TRANSCRIPTION_RECONCILE_ENABLED`` (default on; ``0/false/no/off`` turns it off)."""
    env_flag = os.getenv("DALTON_TRANSCRIPTION_RECONCILE_ENABLED", "1").strip().lower()
    return env_flag not in ("0", "false", "no", "off")


def is_health_on_startup_enabled() -> bool:
    """``DALTON_HEALTH_ON_STARTUP`` (default on; ``0/false/no`` turns it off)."""
    return os.getenv("DALTON_HEALTH_ON_STARTUP", "1").strip().lower() not in ("0", "false", "no")


def is_workspace_file_gc_disabled() -> bool:
    """True only when ``DALTON_WORKSPACE_FILE_GC_DISABLED`` is exactly ``1``."""
    return os.environ.get("DALTON_WORKSPACE_FILE_GC_DISABLED") == "1"


def get_dalton_drain_target_env() -> str:
    """Return ``DALTON_DRAIN_TARGET`` (trimmed, empty if unset)."""
    return (os.getenv("DALTON_DRAIN_TARGET") or "").strip()
