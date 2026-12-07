"""Field metadata, credential groups, and KeySpec projection for deployment credentials.

All UI metadata, secrecy flags, group pairing rules, and write allowlists live
in Dalton here; upstream ``setup_settings/catalog.py`` receives only a thin
projection of ``KeySpec(name, group, provider)``.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

from src.dalton.capabilities import (
    CapabilityId,
    _is_concrete_url_env,
    effective_capabilities,
)
from src.dalton.profile import DeploymentProfile, resolve_profile
from src.dalton.settings import (
    SERVER_ONLY_CREDENTIAL_ENV_NAMES,
    STATIC_CATALOG_LLM_SECRET_ENV_NAMES,
    _is_valid_llm_env_key,
    get_catalog_llm_secret_env_names,
)

if TYPE_CHECKING:
    from src.server.services.setup_settings.catalog import KeySpec

logger = logging.getLogger(__name__)

InputKind = Literal[
    "secret",
    "secret_list",
    "text",
    "url",
    "boolean",
    "boolean_one",
    "select",
    "textarea",
]
RestartKind = Literal[
    "none",
    "next_turn",
    "new_sandbox",
    "rebuild_edge",
    "sandbox_hint",
    "gateway_hint",
    "transcription_hint",
]
BatchNumber = Literal[1, 2, 3, 4]

#: Single authoritative open-batch gate shared by catalog projection, DB row
#: filtering, store validation, credential probes, and admin REST routes (§2.1, §5.3.2, §5.4.2).
#: Step 4d opens Batch 4 by setting this to ``4``.
DEFAULT_MAX_BATCH: BatchNumber = 4

#: Minimum batch number for which declarative ``owner`` filtering is enforced on
#: GET / PUT / ``/test`` / runtime ``effective_values``. Step 4d enables owner
#: filtering across Batches 1–4 together with UI collapse/expand wiring (§2.1, §5.4.2).
OWNER_FILTER_MIN_BATCH: BatchNumber = 1

ALL_PROFILES: frozenset[DeploymentProfile] = frozenset(
    {DeploymentProfile.CORE, DeploymentProfile.EVERFLOW}
)
CORE_ONLY_PROFILES: frozenset[DeploymentProfile] = frozenset(
    {DeploymentProfile.CORE}
)
EVERFLOW_ONLY_PROFILES: frozenset[DeploymentProfile] = frozenset(
    {DeploymentProfile.EVERFLOW}
)

PlatformPredicate = Literal["local_auth", "channel_gateway_topology"]
CapabilityPredicate = Literal["whisper_worker"]


@dataclass(frozen=True)
class PlatformOwner:
    """Platform-level field or top-level capability switch (§2.1)."""

    predicate: PlatformPredicate | None = None


@dataclass(frozen=True)
class CapabilityOwner:
    """Field owned by one or more capabilities (enabled when ANY listed capability is active)."""

    capabilities: tuple[CapabilityId, ...]
    predicate: CapabilityPredicate | None = None


@dataclass(frozen=True)
class PluginOwner:
    """Field owned by one or more plugins (step 4g wires plugin manifest blueprints)."""

    plugins: tuple[str, ...]
    servers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class WebProviderOwner:
    """Field owned by a web search / fetch provider declared in ``web_providers.json``."""

    provider: str


@dataclass(frozen=True)
class LlmProviderOwner:
    """Field owned by an active LLM provider in the compiled ``ModelConfig``."""

    provider: str


CredentialOwner = (
    PlatformOwner
    | CapabilityOwner
    | PluginOwner
    | WebProviderOwner
    | LlmProviderOwner
)

PLATFORM_OWNER = PlatformOwner()


def serialize_field_owner(owner: CredentialOwner) -> dict[str, Any]:
    """Serialize a :class:`CredentialOwner` into a JSON-safe metadata dict for admin ``GET``."""
    if isinstance(owner, PlatformOwner):
        payload: dict[str, Any] = {"kind": "platform"}
        if owner.predicate is not None:
            payload["predicate"] = owner.predicate
        return payload
    if isinstance(owner, CapabilityOwner):
        payload = {
            "kind": "capability",
            "capabilities": [cap.value for cap in owner.capabilities],
        }
        if owner.predicate is not None:
            payload["predicate"] = owner.predicate
        return payload
    if isinstance(owner, PluginOwner):
        return {"kind": "plugin", "plugins": list(owner.plugins)}
    if isinstance(owner, WebProviderOwner):
        return {"kind": "web_provider", "provider": owner.provider}
    if isinstance(owner, LlmProviderOwner):
        return {"kind": "llm_provider", "provider": owner.provider}
    raise TypeError(f"Unsupported CredentialOwner: {owner!r}")

# ── Batch 1 key names ───────────────────────────────────────────────────────
GOOGLE_OAUTH_CLIENT_ID_KEY = "DALTON_GOOGLE_OAUTH_CLIENT_ID"
GOOGLE_OAUTH_CLIENT_SECRET_KEY = "DALTON_GOOGLE_OAUTH_CLIENT_SECRET"
FEISHU_APP_ID_KEY = "DALTON_FEISHU_APP_ID"
FEISHU_APP_SECRET_KEY = "DALTON_FEISHU_APP_SECRET"
FEISHU_ENCRYPT_KEY = "DALTON_FEISHU_ENCRYPT_KEY"
FEISHU_VERIFICATION_TOKEN_KEY = "DALTON_FEISHU_VERIFICATION_TOKEN"
DALTON_CAP_GOOGLE_CALENDAR_KEY = "DALTON_CAP_GOOGLE_CALENDAR"
DALTON_CAP_GOOGLE_GMAIL_KEY = "DALTON_CAP_GOOGLE_GMAIL"
DALTON_CAP_FEISHU_CALENDAR_KEY = "DALTON_CAP_FEISHU_CALENDAR"
DALTON_CAP_FEISHU_MAIL_KEY = "DALTON_CAP_FEISHU_MAIL"

# ── Batch 2 key names (B2 / B3 / B4) ────────────────────────────────────────
SEC_USER_AGENT_KEY = "SEC_USER_AGENT"
EDGAR_IDENTITY_KEY = "EDGAR_IDENTITY"
DALTON_SEC_USER_AGENT_KEY = "DALTON_SEC_USER_AGENT"
DALTON_DATA_TASK_SEC_USER_AGENT_KEY = "DALTON_DATA_TASK_SEC_USER_AGENT"
SEC_IDENTITY_ENV_KEYS: tuple[str, ...] = (
    SEC_USER_AGENT_KEY,
    EDGAR_IDENTITY_KEY,
    DALTON_SEC_USER_AGENT_KEY,
    DALTON_DATA_TASK_SEC_USER_AGENT_KEY,
)

FMP_API_KEY = "FMP_API_KEY"

TAVILY_API_KEY = "TAVILY_API_KEY"
SERPER_API_KEY = "SERPER_API_KEY"
EXA_API_KEY = "EXA_API_KEY"
BOCHA_API_KEY = "BOCHA_API_KEY"
PARALLEL_API_KEY = "PARALLEL_API_KEY"
FIRECRAWL_API_KEY = "FIRECRAWL_API_KEY"

MAX_FIRECRAWL_WEB_POOL_SIZE = 16
FIRECRAWL_POOL_KEY_RE = re.compile(r"^FIRECRAWL_API_KEY(?:_([2-9]|[1-9][0-9]+))?$")


def firecrawl_slot_key(slot: int) -> str:
    """Return the environment variable name for 1-indexed Firecrawl pool ``slot``."""
    if slot < 1:
        raise ValueError(f"Firecrawl slot must be >= 1, got {slot!r}")
    return FIRECRAWL_API_KEY if slot == 1 else f"{FIRECRAWL_API_KEY}_{slot}"


def parse_firecrawl_slot(name: str) -> int | None:
    """Return the 1-indexed slot number for a Firecrawl pool key, or ``None``."""
    match = FIRECRAWL_POOL_KEY_RE.fullmatch(name)
    if match is None:
        return None
    suffix = match.group(1)
    return 1 if suffix is None else int(suffix)


def is_firecrawl_pool_key(name: str) -> bool:
    """Return True iff ``name`` is ``FIRECRAWL_API_KEY`` or ``FIRECRAWL_API_KEY_k`` (k >= 2)."""
    return isinstance(name, str) and FIRECRAWL_POOL_KEY_RE.fullmatch(name.strip()) is not None


FIRECRAWL_WEB_POOL_KEYS: tuple[str, ...] = tuple(
    firecrawl_slot_key(i) for i in range(1, MAX_FIRECRAWL_WEB_POOL_SIZE + 1)
)

SANDBOX_PROVIDER_KEY = "SANDBOX_PROVIDER"
DAYTONA_API_KEY = "DAYTONA_API_KEY"
E2B_API_KEY = "E2B_API_KEY"
# Operator-only internal sandbox platform-secret namespace rows (never exposed in web UI).
DAYTONA_SECRET_NAMESPACE_KEY = "DAYTONA_SECRET_NAMESPACE"
E2B_SECRET_NAMESPACE_KEY = "E2B_SECRET_NAMESPACE"
SANDBOX_SECRET_NAMESPACE_KEYS: tuple[str, ...] = (
    DAYTONA_SECRET_NAMESPACE_KEY,
    E2B_SECRET_NAMESPACE_KEY,
)

BRAND_NAME_KEY = "BRAND_NAME"
DALTON_TIMEZONE_KEY = "DALTON_TIMEZONE"
DALTON_INVITE_EMAIL_DOMAIN_KEY = "DALTON_INVITE_EMAIL_DOMAIN"
DALTON_DISABLED_PROVIDERS_KEY = "DALTON_DISABLED_PROVIDERS"
DALTON_ASSIST_FALLBACK_MODEL_KEY = "DALTON_ASSIST_FALLBACK_MODEL"
DALTON_BUDGET_GATE_KEY = "DALTON_BUDGET_GATE"
DALTON_ARTIFACT_PUBLISHING_ENABLED_KEY = "DALTON_ARTIFACT_PUBLISHING_ENABLED"
DALTON_CAP_COLLEAGUE_SHARING_KEY = "DALTON_CAP_COLLEAGUE_SHARING"
DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY = "DALTON_COLLEAGUE_DISPATCH_ENABLED"

PLUGIN_MARKETPLACE_URL_KEY = "PLUGIN_MARKETPLACE_URL"
PLUGIN_MARKETPLACE_TOKEN_KEY = "PLUGIN_MARKETPLACE_TOKEN"

APNS_KEY_ID_KEY = "APNS_KEY_ID"
APNS_TEAM_ID_KEY = "APNS_TEAM_ID"
APNS_PRIVATE_KEY_KEY = "APNS_PRIVATE_KEY"
APNS_PRIVATE_KEY_PATH_KEY = "APNS_PRIVATE_KEY_PATH"
APNS_BUNDLE_IDS_KEY = "APNS_BUNDLE_IDS"
APNS_ENV_LOCK_KEYS: tuple[str, ...] = (
    APNS_KEY_ID_KEY,
    APNS_TEAM_ID_KEY,
    APNS_PRIVATE_KEY_KEY,
    APNS_BUNDLE_IDS_KEY,
    APNS_PRIVATE_KEY_PATH_KEY,
)

# ── Batch 3 key names (B5: channel bots & runtime toggles) ──────────────────
DALTON_CAP_CHANNEL_GATEWAY_KEY = "DALTON_CAP_CHANNEL_GATEWAY"
DALTON_CAP_CHANNEL_FEISHU_KEY = "DALTON_CAP_CHANNEL_FEISHU"
DALTON_CAP_CHANNEL_DISCORD_KEY = "DALTON_CAP_CHANNEL_DISCORD"
DALTON_CAP_CHANNEL_WEIXIN_KEY = "DALTON_CAP_CHANNEL_WEIXIN"
DALTON_NOTIFY_VIA_GATEWAY_KEY = "DALTON_NOTIFY_VIA_GATEWAY"
FEISHU_SEND_CARD_TIMEOUT_S_KEY = "FEISHU_SEND_CARD_TIMEOUT_S"
DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY = "DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS"
DALTON_DISCORD_BOT_TOKEN_KEY = "DALTON_DISCORD_BOT_TOKEN"
DALTON_DISCORD_APPLICATION_ID_KEY = "DALTON_DISCORD_APPLICATION_ID"
WEB_BASE_URL_KEY = "WEB_BASE_URL"
DALTON_FEISHU_ENABLED_KEY = "DALTON_FEISHU_ENABLED"
DALTON_DISCORD_ENABLED_KEY = "DALTON_DISCORD_ENABLED"
DALTON_WEIXIN_ENABLED_KEY = "DALTON_WEIXIN_ENABLED"
DALTON_STATUS_FEEDBACK_ENABLED_KEY = "DALTON_STATUS_FEEDBACK_ENABLED"
DALTON_FEISHU_STATUS_FEEDBACK_ENABLED_KEY = "DALTON_FEISHU_STATUS_FEEDBACK_ENABLED"
DALTON_DISCORD_STATUS_FEEDBACK_ENABLED_KEY = "DALTON_DISCORD_STATUS_FEEDBACK_ENABLED"
DALTON_WEIXIN_STATUS_FEEDBACK_ENABLED_KEY = "DALTON_WEIXIN_STATUS_FEEDBACK_ENABLED"

# ── Batch 4 key names (B6: fallback LLMs, embeddings, and transcription/Whisper) ──
# LLM API key fields and *_llm credential groups are derived dynamically from
# the compiled model catalog (``iter_active_llm_field_specs()`` / ``providers.json``
# + ``native_overlay.json``); only keys referenced by cross-field aliases or
# fallback isolation rules are named as constants here.
OPENAI_API_KEY = "OPENAI_API_KEY"
GEMINI_API_KEY = "GEMINI_API_KEY"
GOOGLE_API_KEY = "GOOGLE_API_KEY"  # compat env-lock alias for gemini_llm

_LLM_PROVIDER_ENV_LOCK_ALIASES: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {"gemini": (GOOGLE_API_KEY,)}
)
_LLM_ACCESS_TYPES: frozenset[str] = frozenset({"api_key", "coding_plan"})

DALTON_CAP_CONVERSATION_ARCHIVE_KEY = "DALTON_CAP_CONVERSATION_ARCHIVE"
DALTON_EMBEDDING_PROVIDER_KEY = "DALTON_EMBEDDING_PROVIDER"
DALTON_EMBEDDING_MODEL_KEY = "DALTON_EMBEDDING_MODEL"
DALTON_EMBEDDING_API_MODEL_KEY = "DALTON_EMBEDDING_API_MODEL"
DALTON_EMBEDDING_DIMENSIONS_KEY = "DALTON_EMBEDDING_DIMENSIONS"
# A-class .env-only endpoint overrides (not web-editable or probe draft keys).
DALTON_EMBEDDING_BASE_URL_KEY = "DALTON_EMBEDDING_BASE_URL"
DALTON_EMBEDDING_API_KEY = "DALTON_EMBEDDING_API_KEY"
DALTON_EMBEDDING_TASK_TYPE_DOC_KEY = "DALTON_EMBEDDING_TASK_TYPE_DOC"
DALTON_EMBEDDING_TASK_TYPE_QUERY_KEY = "DALTON_EMBEDDING_TASK_TYPE_QUERY"
DALTON_EMBED_MAX_CONCURRENCY_KEY = "DALTON_EMBED_MAX_CONCURRENCY"

DALTON_CAP_TRANSCRIPTION_KEY = "DALTON_CAP_TRANSCRIPTION"
DALTON_TRANSCRIPTION_ENABLED_KEY = "DALTON_TRANSCRIPTION_ENABLED"  # compat env-lock alias
# A-class .env-only endpoint override (not a web-editable or probe draft key).
DALTON_WHISPER_API_BASE_URL_KEY = "DALTON_WHISPER_API_BASE_URL"
DALTON_WHISPER_API_KEY = "DALTON_WHISPER_API_KEY"
DALTON_WHISPER_MODEL_KEY = "DALTON_WHISPER_MODEL"
DALTON_WHISPER_RESPONSE_FORMAT_KEY = "DALTON_WHISPER_RESPONSE_FORMAT"
DALTON_WHISPER_ALLOW_NO_AUTH_KEY = "DALTON_WHISPER_ALLOW_NO_AUTH"

BATCH4_ENV_LOCK_ALIASES: tuple[str, ...] = (
    GOOGLE_API_KEY,
    DALTON_TRANSCRIPTION_ENABLED_KEY,
)

BATCH4_LLM_SECRET_ENV_NAMES: tuple[str, ...] = STATIC_CATALOG_LLM_SECRET_ENV_NAMES

# Single shared full known server-only secret set (derived from
# ``src.dalton.settings.SERVER_ONLY_CREDENTIAL_ENV_NAMES`` plus Firecrawl pool slots 2..16).
# FMP_API_KEY stays excluded per §2.3 / §3.2.
DEPLOYMENT_SECRET_ENV_NAMES: tuple[str, ...] = tuple(
    sorted(SERVER_ONLY_CREDENTIAL_ENV_NAMES | frozenset(FIRECRAWL_WEB_POOL_KEYS))
)


@dataclass(frozen=True)
class DaltonDeploymentFieldSpec:
    """Declarative metadata for one deployment-level credential or setting."""

    name: str
    group: str
    provider: str
    section: str
    label_zh: str
    label_en: str
    secret: bool
    credential_group: str | None = None
    pair_with: str | None = None
    input_kind: InputKind = "text"
    owner: CredentialOwner = PLATFORM_OWNER
    profiles: frozenset[DeploymentProfile] = ALL_PROFILES
    requires_restart: RestartKind = "none"
    test_kind: str | None = None
    batch: BatchNumber = 1


@dataclass(frozen=True)
class CredentialGroupSpec:
    """Atomicity and source-resolution rules for a logical credential group."""

    group: str
    keys: tuple[str, ...]
    pair_required: bool
    vault_fallback: bool = False
    env_lock_keys: tuple[str, ...] = ()
    batch: BatchNumber = 1

    @property
    def lock_keys(self) -> tuple[str, ...]:
        """All env var names that lock this group as ``source='env'`` when set outside the app."""
        return self.env_lock_keys or self.keys


CREDENTIAL_GROUP_SPECS: dict[str, CredentialGroupSpec] = {
    "google_oauth": CredentialGroupSpec(
        group="google_oauth",
        keys=(GOOGLE_OAUTH_CLIENT_ID_KEY, GOOGLE_OAUTH_CLIENT_SECRET_KEY),
        pair_required=True,
        vault_fallback=False,
        batch=1,
    ),
    "feishu_app": CredentialGroupSpec(
        group="feishu_app",
        keys=(FEISHU_APP_ID_KEY, FEISHU_APP_SECRET_KEY),
        pair_required=True,
        vault_fallback=False,
        batch=1,
    ),
    "feishu_event": CredentialGroupSpec(
        group="feishu_event",
        keys=(FEISHU_ENCRYPT_KEY, FEISHU_VERIFICATION_TOKEN_KEY),
        pair_required=False,
        vault_fallback=False,
        batch=1,
    ),
    "sec_identity": CredentialGroupSpec(
        group="sec_identity",
        keys=(SEC_USER_AGENT_KEY,),
        pair_required=False,
        vault_fallback=False,
        env_lock_keys=SEC_IDENTITY_ENV_KEYS,
        batch=2,
    ),
    "fmp": CredentialGroupSpec(
        group="fmp",
        keys=(FMP_API_KEY,),
        pair_required=False,
        vault_fallback=False,
        batch=2,
    ),
    "tavily": CredentialGroupSpec(
        group="tavily",
        keys=(TAVILY_API_KEY,),
        pair_required=False,
        vault_fallback=False,
        batch=2,
    ),
    "serper": CredentialGroupSpec(
        group="serper",
        keys=(SERPER_API_KEY,),
        pair_required=False,
        vault_fallback=False,
        batch=2,
    ),
    "exa": CredentialGroupSpec(
        group="exa",
        keys=(EXA_API_KEY,),
        pair_required=False,
        vault_fallback=False,
        batch=2,
    ),
    "bocha": CredentialGroupSpec(
        group="bocha",
        keys=(BOCHA_API_KEY,),
        pair_required=False,
        vault_fallback=False,
        batch=2,
    ),
    "parallel": CredentialGroupSpec(
        group="parallel",
        keys=(PARALLEL_API_KEY,),
        pair_required=False,
        vault_fallback=False,
        batch=2,
    ),
    "firecrawl_keys": CredentialGroupSpec(
        group="firecrawl_keys",
        keys=FIRECRAWL_WEB_POOL_KEYS,
        pair_required=False,
        vault_fallback=False,
        batch=2,
    ),
    "daytona": CredentialGroupSpec(
        group="daytona",
        keys=(DAYTONA_API_KEY,),
        pair_required=False,
        vault_fallback=False,
        batch=2,
    ),
    "e2b": CredentialGroupSpec(
        group="e2b",
        keys=(E2B_API_KEY,),
        pair_required=False,
        vault_fallback=False,
        batch=2,
    ),
    "plugin_marketplace": CredentialGroupSpec(
        group="plugin_marketplace",
        keys=(PLUGIN_MARKETPLACE_URL_KEY, PLUGIN_MARKETPLACE_TOKEN_KEY),
        pair_required=False,
        vault_fallback=False,
        batch=2,
    ),
    "apns": CredentialGroupSpec(
        group="apns",
        keys=(
            APNS_KEY_ID_KEY,
            APNS_TEAM_ID_KEY,
            APNS_PRIVATE_KEY_KEY,
            APNS_BUNDLE_IDS_KEY,
        ),
        pair_required=True,
        vault_fallback=False,
        env_lock_keys=APNS_ENV_LOCK_KEYS,
        batch=2,
    ),
    "discord_bot": CredentialGroupSpec(
        group="discord_bot",
        keys=(
            DALTON_DISCORD_BOT_TOKEN_KEY,
            DALTON_DISCORD_APPLICATION_ID_KEY,
        ),
        pair_required=False,
        vault_fallback=False,
        batch=3,
    ),
    # Batch 4 (B6): embedding, transcription cap, Whisper ASR
    # (LLM provider ``*_llm`` groups are derived dynamically from the model catalog.)
    "embedding": CredentialGroupSpec(
        group="embedding",
        keys=(
            DALTON_EMBEDDING_PROVIDER_KEY,
            DALTON_EMBEDDING_MODEL_KEY,
            DALTON_EMBEDDING_API_MODEL_KEY,
            DALTON_EMBEDDING_DIMENSIONS_KEY,
            DALTON_EMBEDDING_API_KEY,
            DALTON_EMBEDDING_TASK_TYPE_DOC_KEY,
            DALTON_EMBEDDING_TASK_TYPE_QUERY_KEY,
            DALTON_EMBED_MAX_CONCURRENCY_KEY,
        ),
        pair_required=False,
        vault_fallback=False,
        batch=4,
    ),
    "transcription": CredentialGroupSpec(
        group="transcription",
        keys=(DALTON_CAP_TRANSCRIPTION_KEY,),
        pair_required=False,
        vault_fallback=False,
        env_lock_keys=(
            DALTON_CAP_TRANSCRIPTION_KEY,
            DALTON_TRANSCRIPTION_ENABLED_KEY,
        ),
        batch=4,
    ),
    "whisper_asr": CredentialGroupSpec(
        group="whisper_asr",
        keys=(
            DALTON_WHISPER_API_KEY,
            DALTON_WHISPER_MODEL_KEY,
            DALTON_WHISPER_RESPONSE_FORMAT_KEY,
            DALTON_WHISPER_ALLOW_NO_AUTH_KEY,
        ),
        pair_required=False,
        vault_fallback=False,
        batch=4,
    ),
}

_GOOGLE_OAUTH_OWNER = CapabilityOwner(
    (CapabilityId.GOOGLE_CALENDAR, CapabilityId.GOOGLE_GMAIL)
)
_FEISHU_APP_OWNER = CapabilityOwner(
    (
        CapabilityId.FEISHU_CALENDAR,
        CapabilityId.FEISHU_MAIL,
        CapabilityId.CHANNEL_FEISHU,
        CapabilityId.FEISHU_DOCS,
    )
)
_FEISHU_EVENT_OWNER = CapabilityOwner(
    (CapabilityId.FEISHU_CALENDAR, CapabilityId.FEISHU_MAIL)
)
# Personal connector capabilities control member authorization and chat tools
# independently of admin credential maintenance: Google OAuth and Feishu event
# credentials remain visible, writable, probable, and exported regardless of
# whether these 4 switches are ON or OFF.
_UNFILTERED_CREDENTIAL_OWNER_CAPABILITIES: frozenset[CapabilityId] = frozenset(
    {
        CapabilityId.GOOGLE_CALENDAR,
        CapabilityId.GOOGLE_GMAIL,
        CapabilityId.FEISHU_CALENDAR,
        CapabilityId.FEISHU_MAIL,
    }
)
_COLLEAGUE_SHARING_OWNER = CapabilityOwner((CapabilityId.COLLEAGUE_SHARING,))
_CHANNEL_GATEWAY_TOPOLOGY_OWNER = PlatformOwner(predicate="channel_gateway_topology")
_CHANNEL_GATEWAY_OWNER = CapabilityOwner((CapabilityId.CHANNEL_GATEWAY,))
_CHANNEL_FEISHU_OWNER = CapabilityOwner((CapabilityId.CHANNEL_FEISHU,))
_CHANNEL_DISCORD_OWNER = CapabilityOwner((CapabilityId.CHANNEL_DISCORD,))
_CHANNEL_WEIXIN_OWNER = CapabilityOwner((CapabilityId.CHANNEL_WEIXIN,))
_CONVERSATION_ARCHIVE_OWNER = CapabilityOwner((CapabilityId.CONVERSATION_ARCHIVE,))
_WHISPER_WORKER_OWNER = CapabilityOwner(
    (CapabilityId.TRANSCRIPTION,), predicate="whisper_worker"
)
_LOCAL_AUTH_OWNER = PlatformOwner(predicate="local_auth")

BATCH1_FIELD_SPECS: tuple[DaltonDeploymentFieldSpec, ...] = (
    DaltonDeploymentFieldSpec(
        name=GOOGLE_OAUTH_CLIENT_ID_KEY,
        group="oauth",
        provider="google",
        section="calendar_mail",
        label_zh="Google OAuth 客户端 ID",
        label_en="Google OAuth Client ID",
        secret=False,
        credential_group="google_oauth",
        pair_with=GOOGLE_OAUTH_CLIENT_SECRET_KEY,
        input_kind="text",
        owner=_GOOGLE_OAUTH_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind="google_oauth",
        batch=1,
    ),
    DaltonDeploymentFieldSpec(
        name=GOOGLE_OAUTH_CLIENT_SECRET_KEY,
        group="oauth",
        provider="google",
        section="calendar_mail",
        label_zh="Google OAuth 客户端密钥",
        label_en="Google OAuth Client Secret",
        secret=True,
        credential_group="google_oauth",
        pair_with=GOOGLE_OAUTH_CLIENT_ID_KEY,
        input_kind="secret",
        owner=_GOOGLE_OAUTH_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind="google_oauth",
        batch=1,
    ),
    DaltonDeploymentFieldSpec(
        name=FEISHU_APP_ID_KEY,
        group="feishu",
        provider="feishu",
        section="feishu_app",
        label_zh="飞书应用 App ID",
        label_en="Feishu App ID",
        secret=False,
        credential_group="feishu_app",
        pair_with=FEISHU_APP_SECRET_KEY,
        input_kind="text",
        owner=_FEISHU_APP_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="gateway_hint",
        test_kind="feishu_app",
        batch=1,
    ),
    DaltonDeploymentFieldSpec(
        name=FEISHU_APP_SECRET_KEY,
        group="feishu",
        provider="feishu",
        section="feishu_app",
        label_zh="飞书应用 App Secret",
        label_en="Feishu App Secret",
        secret=True,
        credential_group="feishu_app",
        pair_with=FEISHU_APP_ID_KEY,
        input_kind="secret",
        owner=_FEISHU_APP_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="gateway_hint",
        test_kind="feishu_app",
        batch=1,
    ),
    DaltonDeploymentFieldSpec(
        name=FEISHU_ENCRYPT_KEY,
        group="feishu",
        provider="feishu",
        section="feishu_app",
        label_zh="飞书事件加密密钥（Encrypt Key）",
        label_en="Feishu Event Encrypt Key",
        secret=True,
        credential_group="feishu_event",
        pair_with=FEISHU_VERIFICATION_TOKEN_KEY,
        input_kind="secret",
        owner=_FEISHU_EVENT_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind=None,
        batch=1,
    ),
    DaltonDeploymentFieldSpec(
        name=FEISHU_VERIFICATION_TOKEN_KEY,
        group="feishu",
        provider="feishu",
        section="feishu_app",
        label_zh="飞书事件验证令牌（Verification Token）",
        label_en="Feishu Event Verification Token",
        secret=True,
        credential_group="feishu_event",
        pair_with=FEISHU_ENCRYPT_KEY,
        input_kind="secret",
        owner=_FEISHU_EVENT_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind=None,
        batch=1,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_CAP_GOOGLE_CALENDAR_KEY,
        group="oauth",
        provider="google",
        section="calendar_mail",
        label_zh="Google 个人日历连接能力",
        label_en="Google Personal Calendar",
        secret=False,
        credential_group=None,
        input_kind="boolean",
        owner=PLATFORM_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind=None,
        batch=1,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_CAP_GOOGLE_GMAIL_KEY,
        group="oauth",
        provider="google",
        section="calendar_mail",
        label_zh="Gmail 个人邮箱连接能力",
        label_en="Gmail Personal Mail",
        secret=False,
        credential_group=None,
        input_kind="boolean",
        owner=PLATFORM_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind=None,
        batch=1,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_CAP_FEISHU_CALENDAR_KEY,
        group="feishu",
        provider="feishu",
        section="feishu_app",
        label_zh="飞书个人日历连接能力",
        label_en="Feishu Personal Calendar",
        secret=False,
        credential_group=None,
        input_kind="boolean",
        owner=PLATFORM_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind=None,
        batch=1,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_CAP_FEISHU_MAIL_KEY,
        group="feishu",
        provider="feishu",
        section="feishu_app",
        label_zh="飞书个人邮箱连接能力",
        label_en="Feishu Personal Mail",
        secret=False,
        credential_group=None,
        input_kind="boolean",
        owner=PLATFORM_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind=None,
        batch=1,
    ),
)

@dataclass(frozen=True)
class _PluginBlueprintFieldOverlay:
    """Dalton UI, credential-group, restart, and probe overlay for plugin-declared blueprints."""

    group: str
    provider: str
    section: str
    label_zh: str
    label_en: str
    secret: bool
    credential_group: str | None = None
    input_kind: InputKind = "secret"
    requires_restart: RestartKind = "sandbox_hint"
    test_kind: str | None = None
    batch: BatchNumber = 2


@dataclass(frozen=True)
class _WebProviderFieldOverlay:
    """Dalton UI, pooling, restart, and probe overlay for web search / fetch providers."""

    label_zh: str
    label_en: str
    credential_group: str
    input_kind: InputKind = "secret"
    requires_restart: RestartKind = "next_turn"
    test_kind: str | None = None
    batch: BatchNumber = 2


_PLUGIN_BLUEPRINT_FIELD_OVERLAYS: Mapping[str, _PluginBlueprintFieldOverlay] = MappingProxyType(
    {
        SEC_USER_AGENT_KEY: _PluginBlueprintFieldOverlay(
            group="data",
            provider="sec",
            section="market_sec",
            label_zh="SEC EDGAR 合规身份（User-Agent）",
            label_en="SEC EDGAR Identity (User-Agent)",
            secret=False,
            credential_group="sec_identity",
            input_kind="text",
            requires_restart="sandbox_hint",
            test_kind=None,
            batch=2,
        ),
        FMP_API_KEY: _PluginBlueprintFieldOverlay(
            group="data",
            provider="fmp",
            section="market_sec",
            label_zh="FMP 金融行情与财务 API 密钥",
            label_en="FMP Financial Data API Key",
            secret=True,
            credential_group="fmp",
            input_kind="secret",
            requires_restart="sandbox_hint",
            test_kind="fmp",
            batch=2,
        ),
        FIRECRAWL_API_KEY: _PluginBlueprintFieldOverlay(
            group="fetch",
            provider="firecrawl",
            section="web_search",
            label_zh="Firecrawl 网页抓取密钥池",
            label_en="Firecrawl API Key Pool",
            secret=True,
            credential_group="firecrawl_keys",
            input_kind="secret_list",
            requires_restart="none",
            test_kind="firecrawl_keys",
            batch=2,
        ),
    }
)

_WEB_PROVIDER_FIELD_OVERLAYS: Mapping[str, _WebProviderFieldOverlay] = MappingProxyType(
    {
        "tavily": _WebProviderFieldOverlay(
            label_zh="Tavily 网页搜索 API 密钥",
            label_en="Tavily Search API Key",
            credential_group="tavily",
            input_kind="secret",
            requires_restart="next_turn",
            test_kind="tavily",
            batch=2,
        ),
        "serper": _WebProviderFieldOverlay(
            label_zh="Serper Google 搜索 API 密钥",
            label_en="Serper Search API Key",
            credential_group="serper",
            input_kind="secret",
            requires_restart="next_turn",
            test_kind="serper",
            batch=2,
        ),
        "exa": _WebProviderFieldOverlay(
            label_zh="Exa 语义搜索 API 密钥",
            label_en="Exa Search API Key",
            credential_group="exa",
            input_kind="secret",
            requires_restart="next_turn",
            test_kind="exa",
            batch=2,
        ),
        "bocha": _WebProviderFieldOverlay(
            label_zh="博查（Bocha）中文搜索 API 密钥",
            label_en="Bocha Search API Key",
            credential_group="bocha",
            input_kind="secret",
            requires_restart="next_turn",
            test_kind="bocha",
            batch=2,
        ),
        "parallel": _WebProviderFieldOverlay(
            label_zh="Parallel 网页深度检索 API 密钥",
            label_en="Parallel Search API Key",
            credential_group="parallel",
            input_kind="secret",
            requires_restart="next_turn",
            test_kind="parallel",
            batch=2,
        ),
        "firecrawl": _WebProviderFieldOverlay(
            label_zh="Firecrawl 网页抓取密钥池",
            label_en="Firecrawl API Key Pool",
            credential_group="firecrawl_keys",
            input_kind="secret_list",
            requires_restart="none",
            test_kind="firecrawl_keys",
            batch=2,
        ),
    }
)

# Static Batch 2 (B4) fields: sandbox, brand/policy, plugin marketplace, and APNs (18 fields).
# Class c fields (B2 market/SEC plugin blueprints & B3 web search/fetch providers) are derived
# dynamically from plugin ``deployment_blueprints`` and ``get_web_providers()`` (§2.1, §5.4.2 4g).
BATCH2_STATIC_FIELD_SPECS: tuple[DaltonDeploymentFieldSpec, ...] = (
    # B4: Sandbox runtime & cloud providers (3 open fields)
    DaltonDeploymentFieldSpec(
        name=SANDBOX_PROVIDER_KEY,
        group="sandbox",
        provider="sandbox",
        section="sandbox",
        label_zh="默认代码执行沙箱提供商",
        label_en="Default Sandbox Provider",
        secret=False,
        credential_group=None,
        input_kind="select",
        profiles=ALL_PROFILES,
        requires_restart="new_sandbox",
        test_kind=None,
        batch=2,
    ),
    DaltonDeploymentFieldSpec(
        name=DAYTONA_API_KEY,
        group="sandbox",
        provider="daytona",
        section="sandbox",
        label_zh="Daytona 云沙箱 API 密钥",
        label_en="Daytona API Key",
        secret=True,
        credential_group="daytona",
        input_kind="secret",
        profiles=ALL_PROFILES,
        requires_restart="new_sandbox",
        test_kind="daytona",
        batch=2,
    ),
    DaltonDeploymentFieldSpec(
        name=E2B_API_KEY,
        group="sandbox",
        provider="e2b",
        section="sandbox",
        label_zh="E2B 云沙箱 API 密钥",
        label_en="E2B API Key",
        secret=True,
        credential_group="e2b",
        input_kind="secret",
        profiles=ALL_PROFILES,
        requires_restart="new_sandbox",
        test_kind="e2b",
        batch=2,
    ),
    # B4: General brand, team policies & collaboration toggles (9 open fields)
    DaltonDeploymentFieldSpec(
        name=BRAND_NAME_KEY,
        group="general",
        provider="brand",
        section="general_policy",
        label_zh="系统显示品牌名称",
        label_en="Display Brand Name",
        secret=False,
        credential_group=None,
        input_kind="text",
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind=None,
        batch=2,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_TIMEZONE_KEY,
        group="general",
        provider="timezone",
        section="general_policy",
        label_zh="部署默认时区（IANA）",
        label_en="Deployment Default Timezone (IANA)",
        secret=False,
        credential_group=None,
        input_kind="text",
        profiles=ALL_PROFILES,
        requires_restart="next_turn",
        test_kind=None,
        batch=2,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_INVITE_EMAIL_DOMAIN_KEY,
        group="general",
        provider="invite",
        section="general_policy",
        label_zh="本地账号默认内部邮箱域名后缀",
        label_en="Local Account Default Email Domain",
        secret=False,
        credential_group=None,
        input_kind="text",
        owner=_LOCAL_AUTH_OWNER,
        profiles=CORE_ONLY_PROFILES,
        requires_restart="none",
        test_kind=None,
        batch=2,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_DISABLED_PROVIDERS_KEY,
        group="general",
        provider="models",
        section="general_policy",
        label_zh="全局熔断禁用模型供应商列表",
        label_en="Globally Disabled Model Providers",
        secret=False,
        credential_group=None,
        input_kind="text",
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind=None,
        batch=2,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_ASSIST_FALLBACK_MODEL_KEY,
        group="general",
        provider="models",
        section="general_policy",
        label_zh="辅助任务兜底模型列表",
        label_en="Assist Task Fallback Models",
        secret=False,
        credential_group=None,
        input_kind="text",
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind=None,
        batch=2,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_BUDGET_GATE_KEY,
        group="general",
        provider="budget",
        section="general_policy",
        label_zh="团队每日费用硬门禁开关",
        label_en="Team Daily Budget Hard Gate",
        secret=False,
        credential_group=None,
        input_kind="boolean_one",
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind=None,
        batch=2,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_ARTIFACT_PUBLISHING_ENABLED_KEY,
        group="general",
        provider="artifacts",
        section="general_policy",
        label_zh="产物发布、版本与划词评论总开关",
        label_en="Artifact Publishing & Comments",
        secret=False,
        credential_group=None,
        input_kind="boolean",
        profiles=ALL_PROFILES,
        requires_restart="next_turn",
        test_kind=None,
        batch=2,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_CAP_COLLEAGUE_SHARING_KEY,
        group="general",
        provider="sharing",
        section="general_policy",
        label_zh="同事工作区共享与跨区访问能力",
        label_en="Colleague Workspace Sharing",
        secret=False,
        credential_group=None,
        input_kind="boolean",
        profiles=ALL_PROFILES,
        requires_restart="next_turn",
        test_kind=None,
        batch=2,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY,
        group="general",
        provider="sharing",
        section="general_policy",
        label_zh="研究总监向同事工作区派活开关",
        label_en="Colleague Workspace Task Dispatch",
        secret=False,
        credential_group=None,
        input_kind="boolean",
        owner=_COLLEAGUE_SHARING_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="next_turn",
        test_kind=None,
        batch=2,
    ),
    # B4: External plugin marketplace & mobile push (6 open fields)
    DaltonDeploymentFieldSpec(
        name=PLUGIN_MARKETPLACE_URL_KEY,
        group="extensions",
        provider="plugin_marketplace",
        section="extensions_push",
        label_zh="外部插件市场目录地址",
        label_en="Plugin Marketplace Catalog URL",
        secret=False,
        credential_group="plugin_marketplace",
        pair_with=PLUGIN_MARKETPLACE_TOKEN_KEY,
        input_kind="url",
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind="plugin_marketplace",
        batch=2,
    ),
    DaltonDeploymentFieldSpec(
        name=PLUGIN_MARKETPLACE_TOKEN_KEY,
        group="extensions",
        provider="plugin_marketplace",
        section="extensions_push",
        label_zh="私有插件市场只读令牌",
        label_en="Plugin Marketplace Read-Only Token",
        secret=True,
        credential_group="plugin_marketplace",
        pair_with=PLUGIN_MARKETPLACE_URL_KEY,
        input_kind="secret",
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind="plugin_marketplace",
        batch=2,
    ),
    DaltonDeploymentFieldSpec(
        name=APNS_KEY_ID_KEY,
        group="push",
        provider="apns",
        section="extensions_push",
        label_zh="APNs 密钥标识（Key ID）",
        label_en="APNs Key ID",
        secret=False,
        credential_group="apns",
        input_kind="text",
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind=None,
        batch=2,
    ),
    DaltonDeploymentFieldSpec(
        name=APNS_TEAM_ID_KEY,
        group="push",
        provider="apns",
        section="extensions_push",
        label_zh="Apple 开发者团队 ID（Team ID）",
        label_en="Apple Team ID",
        secret=False,
        credential_group="apns",
        input_kind="text",
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind=None,
        batch=2,
    ),
    DaltonDeploymentFieldSpec(
        name=APNS_PRIVATE_KEY_KEY,
        group="push",
        provider="apns",
        section="extensions_push",
        label_zh="APNs .p8 私钥（PEM）",
        label_en="APNs .p8 Private Key (PEM)",
        secret=True,
        credential_group="apns",
        input_kind="textarea",
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind=None,
        batch=2,
    ),
    DaltonDeploymentFieldSpec(
        name=APNS_BUNDLE_IDS_KEY,
        group="push",
        provider="apns",
        section="extensions_push",
        label_zh="允许推送的客户端 Bundle ID 列表",
        label_en="Allowed APNs Bundle IDs",
        secret=False,
        credential_group="apns",
        input_kind="text",
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind=None,
        batch=2,
    ),
)

BATCH3_FIELD_SPECS: tuple[DaltonDeploymentFieldSpec, ...] = (
    # B5: Channel capability tri-state toggles (4 open fields; EVERFLOW_ONLY_PROFILES until Step 4d UI wiring)
    DaltonDeploymentFieldSpec(
        name=DALTON_CAP_CHANNEL_GATEWAY_KEY,
        group="channels",
        provider="channel_gateway",
        section="channels",
        label_zh="消息渠道网关总能力开关",
        label_en="Channel Gateway Capability",
        secret=False,
        credential_group=None,
        input_kind="boolean",
        owner=_CHANNEL_GATEWAY_TOPOLOGY_OWNER,
        profiles=EVERFLOW_ONLY_PROFILES,
        requires_restart="gateway_hint",
        test_kind=None,
        batch=3,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_CAP_CHANNEL_FEISHU_KEY,
        group="channels",
        provider="feishu",
        section="channels",
        label_zh="飞书机器人与卡片通知能力开关",
        label_en="Feishu Channel Capability",
        secret=False,
        credential_group=None,
        input_kind="boolean",
        owner=_CHANNEL_GATEWAY_OWNER,
        profiles=EVERFLOW_ONLY_PROFILES,
        requires_restart="gateway_hint",
        test_kind=None,
        batch=3,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_CAP_CHANNEL_DISCORD_KEY,
        group="channels",
        provider="discord",
        section="channels",
        label_zh="Discord 机器人频道与私信能力开关",
        label_en="Discord Channel Capability",
        secret=False,
        credential_group=None,
        input_kind="boolean",
        owner=_CHANNEL_GATEWAY_OWNER,
        profiles=EVERFLOW_ONLY_PROFILES,
        requires_restart="gateway_hint",
        test_kind=None,
        batch=3,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_CAP_CHANNEL_WEIXIN_KEY,
        group="channels",
        provider="weixin",
        section="channels",
        label_zh="微信机器人能力开关",
        label_en="Weixin Channel Capability",
        secret=False,
        credential_group=None,
        input_kind="boolean",
        owner=_CHANNEL_GATEWAY_OWNER,
        profiles=EVERFLOW_ONLY_PROFILES,
        requires_restart="gateway_hint",
        test_kind=None,
        batch=3,
    ),
    # B5: Pure backend runtime channel settings (3 open fields)
    DaltonDeploymentFieldSpec(
        name=DALTON_NOTIFY_VIA_GATEWAY_KEY,
        group="channels",
        provider="channel_gateway",
        section="channels",
        label_zh="通知统一经由渠道网关投递",
        label_en="Deliver Notifications via Channel Gateway",
        secret=False,
        credential_group=None,
        input_kind="boolean",
        owner=_CHANNEL_GATEWAY_OWNER,
        profiles=EVERFLOW_ONLY_PROFILES,
        requires_restart="none",
        test_kind=None,
        batch=3,
    ),
    DaltonDeploymentFieldSpec(
        name=FEISHU_SEND_CARD_TIMEOUT_S_KEY,
        group="channels",
        provider="feishu",
        section="channels",
        label_zh="飞书消息卡片发送超时（秒）",
        label_en="Feishu Card Send Timeout (seconds)",
        secret=False,
        credential_group=None,
        input_kind="text",
        owner=_CHANNEL_FEISHU_OWNER,
        profiles=EVERFLOW_ONLY_PROFILES,
        requires_restart="none",
        test_kind=None,
        batch=3,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY,
        group="channels",
        provider="weixin",
        section="channels",
        label_zh="微信同时在线绑定账号上限",
        label_en="Max Concurrent Weixin Accounts",
        secret=False,
        credential_group=None,
        input_kind="text",
        owner=_CHANNEL_WEIXIN_OWNER,
        profiles=EVERFLOW_ONLY_PROFILES,
        requires_restart="none",
        test_kind=None,
        batch=3,
    ),
    # B5: Discord bot credential group (2 open fields)
    DaltonDeploymentFieldSpec(
        name=DALTON_DISCORD_BOT_TOKEN_KEY,
        group="channels",
        provider="discord",
        section="channels",
        label_zh="Discord 机器人令牌（Bot Token）",
        label_en="Discord Bot Token",
        secret=True,
        credential_group="discord_bot",
        pair_with=DALTON_DISCORD_APPLICATION_ID_KEY,
        input_kind="secret",
        owner=_CHANNEL_DISCORD_OWNER,
        profiles=EVERFLOW_ONLY_PROFILES,
        requires_restart="gateway_hint",
        test_kind="discord_bot",
        batch=3,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_DISCORD_APPLICATION_ID_KEY,
        group="channels",
        provider="discord",
        section="channels",
        label_zh="Discord 应用 ID（Application ID，选填）",
        label_en="Discord Application ID (Optional)",
        secret=False,
        credential_group="discord_bot",
        pair_with=DALTON_DISCORD_BOT_TOKEN_KEY,
        input_kind="text",
        owner=_CHANNEL_DISCORD_OWNER,
        profiles=EVERFLOW_ONLY_PROFILES,
        requires_restart="gateway_hint",
        test_kind="discord_bot",
        batch=3,
    ),
    # B5: Gateway runtime settings & status feedback switches (8 open fields)
    DaltonDeploymentFieldSpec(
        name=WEB_BASE_URL_KEY,
        group="channels",
        provider="channel_gateway",
        section="channels",
        label_zh="渠道消息卡片前端跳转根地址",
        label_en="Channel Card Web Base URL",
        secret=False,
        credential_group=None,
        input_kind="url",
        owner=_CHANNEL_GATEWAY_OWNER,
        profiles=EVERFLOW_ONLY_PROFILES,
        requires_restart="gateway_hint",
        test_kind=None,
        batch=3,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_FEISHU_ENABLED_KEY,
        group="channels",
        provider="feishu",
        section="channels",
        label_zh="网关启用飞书机器人适配器",
        label_en="Enable Feishu Adapter in Gateway",
        secret=False,
        credential_group=None,
        input_kind="boolean",
        owner=_CHANNEL_FEISHU_OWNER,
        profiles=EVERFLOW_ONLY_PROFILES,
        requires_restart="gateway_hint",
        test_kind=None,
        batch=3,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_DISCORD_ENABLED_KEY,
        group="channels",
        provider="discord",
        section="channels",
        label_zh="网关启用 Discord 机器人适配器",
        label_en="Enable Discord Adapter in Gateway",
        secret=False,
        credential_group=None,
        input_kind="boolean",
        owner=_CHANNEL_DISCORD_OWNER,
        profiles=EVERFLOW_ONLY_PROFILES,
        requires_restart="gateway_hint",
        test_kind=None,
        batch=3,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_WEIXIN_ENABLED_KEY,
        group="channels",
        provider="weixin",
        section="channels",
        label_zh="网关启用微信机器人适配器",
        label_en="Enable Weixin Adapter in Gateway",
        secret=False,
        credential_group=None,
        input_kind="boolean",
        owner=_CHANNEL_WEIXIN_OWNER,
        profiles=EVERFLOW_ONLY_PROFILES,
        requires_restart="gateway_hint",
        test_kind=None,
        batch=3,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_STATUS_FEEDBACK_ENABLED_KEY,
        group="channels",
        provider="channel_gateway",
        section="channels",
        label_zh="渠道对话进度反馈总开关",
        label_en="Channel Status Feedback Master Switch",
        secret=False,
        credential_group=None,
        input_kind="boolean",
        owner=_CHANNEL_GATEWAY_OWNER,
        profiles=EVERFLOW_ONLY_PROFILES,
        requires_restart="gateway_hint",
        test_kind=None,
        batch=3,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_FEISHU_STATUS_FEEDBACK_ENABLED_KEY,
        group="channels",
        provider="feishu",
        section="channels",
        label_zh="飞书对话进度反馈子开关",
        label_en="Feishu Status Feedback",
        secret=False,
        credential_group=None,
        input_kind="boolean",
        owner=_CHANNEL_FEISHU_OWNER,
        profiles=EVERFLOW_ONLY_PROFILES,
        requires_restart="gateway_hint",
        test_kind=None,
        batch=3,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_DISCORD_STATUS_FEEDBACK_ENABLED_KEY,
        group="channels",
        provider="discord",
        section="channels",
        label_zh="Discord 对话进度反馈子开关",
        label_en="Discord Status Feedback",
        secret=False,
        credential_group=None,
        input_kind="boolean",
        owner=_CHANNEL_DISCORD_OWNER,
        profiles=EVERFLOW_ONLY_PROFILES,
        requires_restart="gateway_hint",
        test_kind=None,
        batch=3,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_WEIXIN_STATUS_FEEDBACK_ENABLED_KEY,
        group="channels",
        provider="weixin",
        section="channels",
        label_zh="微信对话进度反馈子开关",
        label_en="Weixin Status Feedback",
        secret=False,
        credential_group=None,
        input_kind="boolean",
        owner=_CHANNEL_WEIXIN_OWNER,
        profiles=EVERFLOW_ONLY_PROFILES,
        requires_restart="gateway_hint",
        test_kind=None,
        batch=3,
    ),
)

# B6 static fields: conversation archive toggle + 8 embedding params +
# transcription toggle + 4 Whisper ASR params (14 static fields).
# DALTON_EMBEDDING_BASE_URL and DALTON_WHISPER_API_BASE_URL remain A-class .env variables.
# LLM provider API keys are derived dynamically via ``iter_active_llm_field_specs()``.
BATCH4_FIELD_SPECS: tuple[DaltonDeploymentFieldSpec, ...] = (
    # B6: Conversation archive & embedding settings (9 open fields, ALL_PROFILES)
    DaltonDeploymentFieldSpec(
        name=DALTON_CAP_CONVERSATION_ARCHIVE_KEY,
        group="embedding",
        provider="conversation_archive",
        section="llm_embedding_asr",
        label_zh="历史对话语义归档与检索能力开关",
        label_en="Conversation Archive Capability",
        secret=False,
        credential_group=None,
        input_kind="boolean",
        owner=PLATFORM_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind=None,
        batch=4,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_EMBEDDING_PROVIDER_KEY,
        group="embedding",
        provider="embedding",
        section="llm_embedding_asr",
        label_zh="向量嵌入服务提供商",
        label_en="Embedding Provider",
        secret=False,
        credential_group="embedding",
        input_kind="select",
        owner=_CONVERSATION_ARCHIVE_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind="embedding",
        batch=4,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_EMBEDDING_MODEL_KEY,
        group="embedding",
        provider="embedding",
        section="llm_embedding_asr",
        label_zh="向量嵌入模型逻辑名称",
        label_en="Embedding Model Name",
        secret=False,
        credential_group="embedding",
        input_kind="text",
        owner=_CONVERSATION_ARCHIVE_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind="embedding",
        batch=4,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_EMBEDDING_API_MODEL_KEY,
        group="embedding",
        provider="embedding",
        section="llm_embedding_asr",
        label_zh="向量嵌入上游 API 模型覆盖名",
        label_en="Embedding API Model Override",
        secret=False,
        credential_group="embedding",
        input_kind="text",
        owner=_CONVERSATION_ARCHIVE_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind="embedding",
        batch=4,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_EMBEDDING_DIMENSIONS_KEY,
        group="embedding",
        provider="embedding",
        section="llm_embedding_asr",
        label_zh="向量维度大小（1–4000）",
        label_en="Embedding Dimensions (1–4000)",
        secret=False,
        credential_group="embedding",
        input_kind="text",
        owner=_CONVERSATION_ARCHIVE_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind="embedding",
        batch=4,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_EMBEDDING_API_KEY,
        group="embedding",
        provider="embedding",
        section="llm_embedding_asr",
        label_zh="向量嵌入服务专用 API 密钥",
        label_en="Embedding Dedicated API Key",
        secret=True,
        credential_group="embedding",
        input_kind="secret",
        owner=_CONVERSATION_ARCHIVE_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind="embedding",
        batch=4,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_EMBEDDING_TASK_TYPE_DOC_KEY,
        group="embedding",
        provider="embedding",
        section="llm_embedding_asr",
        label_zh="文档入库向量 task_type 参数",
        label_en="Embedding Document Task Type",
        secret=False,
        credential_group="embedding",
        input_kind="text",
        owner=_CONVERSATION_ARCHIVE_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind="embedding",
        batch=4,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_EMBEDDING_TASK_TYPE_QUERY_KEY,
        group="embedding",
        provider="embedding",
        section="llm_embedding_asr",
        label_zh="检索查询向量 task_type 参数",
        label_en="Embedding Query Task Type",
        secret=False,
        credential_group="embedding",
        input_kind="text",
        owner=_CONVERSATION_ARCHIVE_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind="embedding",
        batch=4,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_EMBED_MAX_CONCURRENCY_KEY,
        group="embedding",
        provider="embedding",
        section="llm_embedding_asr",
        label_zh="向量嵌入单进程最大并发数（1–16）",
        label_en="Embedding Max Concurrency (1–16)",
        secret=False,
        credential_group="embedding",
        input_kind="text",
        owner=_CONVERSATION_ARCHIVE_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind="embedding",
        batch=4,
    ),
    # B6: Transcription toggle + Whisper ASR (owner-gated by TRANSCRIPTION + whisper worker)
    DaltonDeploymentFieldSpec(
        name=DALTON_CAP_TRANSCRIPTION_KEY,
        group="transcription",
        provider="transcription",
        section="llm_embedding_asr",
        label_zh="音视频会议录音转写能力总开关",
        label_en="Audio Transcription Capability",
        secret=False,
        credential_group="transcription",
        input_kind="boolean",
        owner=PLATFORM_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind=None,
        batch=4,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_WHISPER_API_KEY,
        group="transcription",
        provider="whisper",
        section="llm_embedding_asr",
        label_zh="Whisper 语音识别专用 API 密钥",
        label_en="Whisper Dedicated API Key",
        secret=True,
        credential_group="whisper_asr",
        input_kind="secret",
        owner=_WHISPER_WORKER_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="transcription_hint",
        test_kind="whisper_asr",
        batch=4,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_WHISPER_MODEL_KEY,
        group="transcription",
        provider="whisper",
        section="llm_embedding_asr",
        label_zh="Whisper 转写模型名称",
        label_en="Whisper Model Name",
        secret=False,
        credential_group="whisper_asr",
        input_kind="text",
        owner=_WHISPER_WORKER_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="transcription_hint",
        test_kind="whisper_asr",
        batch=4,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_WHISPER_RESPONSE_FORMAT_KEY,
        group="transcription",
        provider="whisper",
        section="llm_embedding_asr",
        label_zh="Whisper 接口返回格式",
        label_en="Whisper Response Format",
        secret=False,
        credential_group="whisper_asr",
        input_kind="text",
        owner=_WHISPER_WORKER_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="transcription_hint",
        test_kind="whisper_asr",
        batch=4,
    ),
    DaltonDeploymentFieldSpec(
        name=DALTON_WHISPER_ALLOW_NO_AUTH_KEY,
        group="transcription",
        provider="whisper",
        section="llm_embedding_asr",
        label_zh="允许授信自建免鉴权 Whisper 端点",
        label_en="Allow Unauthenticated Self-Hosted Whisper Endpoint",
        secret=False,
        credential_group="whisper_asr",
        input_kind="boolean",
        owner=_WHISPER_WORKER_OWNER,
        profiles=ALL_PROFILES,
        requires_restart="transcription_hint",
        test_kind="whisper_asr",
        batch=4,
    ),
)

# Active static field registry tuple; tests may monkeypatch this to register temporary fields
# (for example, a temporary tri-state boolean field in unit tests).
# Class c (plugin blueprints & web providers) and Class d (LLM providers) are derived dynamically.
_ACTIVE_FIELD_SPECS: tuple[DaltonDeploymentFieldSpec, ...] = (
    *BATCH1_FIELD_SPECS,
    *BATCH2_STATIC_FIELD_SPECS,
    *BATCH3_FIELD_SPECS,
    *BATCH4_FIELD_SPECS,
)


def _normalize_plugin_name(name: str) -> str:
    return str(name or "").strip().replace("_", "-")


@dataclass(frozen=True)
class _WebProvidersLoadResult:
    """Distinguishes manifest load failure (``loaded=False``) from valid manifests lacking a provider."""

    active: Mapping[str, Any]
    base: Mapping[str, Any]
    loaded: bool


class _CatalogEvalScope:
    """Per-request / per-call cache for Class c manifests and merged MCP server switches."""

    __slots__ = ("plugin_blueprints", "web_providers", "enabled_mcp_names", "enabled_mcp_resolved")

    def __init__(self) -> None:
        self.plugin_blueprints: tuple[Any, ...] | None = None
        self.web_providers: _WebProvidersLoadResult | None = None
        self.enabled_mcp_names: frozenset[str] | None = None
        self.enabled_mcp_resolved: bool = False


_catalog_eval_scope_var: ContextVar[_CatalogEvalScope | None] = ContextVar(
    "dalton_deployment_credentials_catalog_eval_scope",
    default=None,
)


@contextmanager
def catalog_eval_scope() -> Iterator[_CatalogEvalScope]:
    """Reuse plugin blueprints, web manifest, and merged MCP switches within a single operation."""
    existing = _catalog_eval_scope_var.get()
    if existing is not None:
        yield existing
        return
    scope = _CatalogEvalScope()
    token = _catalog_eval_scope_var.set(scope)
    try:
        yield scope
    finally:
        _catalog_eval_scope_var.reset(token)


def _scoped_plugin_blueprints() -> tuple[Any, ...]:
    scope = _catalog_eval_scope_var.get()
    if scope is not None and scope.plugin_blueprints is not None:
        return scope.plugin_blueprints
    from ptc_agent.config.plugins import bundled_deployment_blueprints

    loaded = tuple(bundled_deployment_blueprints(include_disabled=True))
    if scope is not None:
        scope.plugin_blueprints = loaded
    return loaded


def _safe_web_providers() -> _WebProvidersLoadResult:
    """Load active and base web providers without crashing on malformed manifests."""
    scope = _catalog_eval_scope_var.get()
    if scope is not None and scope.web_providers is not None:
        return scope.web_providers
    from src.tools.web.manifest import _load_base_web_providers, get_web_providers

    try:
        active = get_web_providers()
    except Exception as exc:
        logger.warning(
            "Failed to load web providers manifest; hiding web search/fetch rows: %s",
            exc,
        )
        res = _WebProvidersLoadResult(active={}, base={}, loaded=False)
        if scope is not None:
            scope.web_providers = res
        return res
    try:
        base = _load_base_web_providers()
    except Exception as exc:
        logger.warning(
            "Failed to load base web providers manifest; continuing with active providers only: %s",
            exc,
        )
        base = {}
    res = _WebProvidersLoadResult(active=active, base=base, loaded=True)
    if scope is not None:
        scope.web_providers = res
    return res


def _safe_enabled_mcp_server_names() -> frozenset[str] | None:
    """Return enabled MCP server names from runtime merged config, or ``None`` if unavailable."""
    scope = _catalog_eval_scope_var.get()
    if scope is not None and scope.enabled_mcp_resolved:
        return scope.enabled_mcp_names
    from ptc_agent.core.mcp_registry import resolve_enabled_mcp_server_names

    try:
        names: frozenset[str] | None = resolve_enabled_mcp_server_names()
    except Exception as exc:
        logger.warning(
            "Failed to resolve runtime merged MCP servers; skipping MCP switch filter: %s",
            exc,
        )
        names = None
    if scope is not None:
        scope.enabled_mcp_names = names
        scope.enabled_mcp_resolved = True
    return names


def _build_web_provider_field_spec(
    provider_name: str,
    provider_spec: Any,
) -> DaltonDeploymentFieldSpec:
    from src.tools.web.manifest import CAPABILITY_SEARCH

    env_key = str(provider_spec.env_key)
    is_search = bool(provider_spec.capability(CAPABILITY_SEARCH))
    group = "search" if is_search else "fetch"
    overlay = _WEB_PROVIDER_FIELD_OVERLAYS.get(provider_name)
    if overlay is not None:
        return DaltonDeploymentFieldSpec(
            name=env_key,
            group=group,
            provider=provider_name,
            section="web_search",
            label_zh=overlay.label_zh,
            label_en=overlay.label_en,
            secret=True,
            credential_group=overlay.credential_group,
            input_kind=overlay.input_kind,
            owner=WebProviderOwner(provider=provider_name),
            profiles=ALL_PROFILES,
            requires_restart=overlay.requires_restart,
            test_kind=overlay.test_kind,
            batch=overlay.batch,
        )
    display = str(getattr(provider_spec, "display_name", None) or provider_name).strip()
    label_zh = f"{display} 网页搜索 API 密钥" if is_search else f"{display} 网页抓取 API 密钥"
    label_en = f"{display} Search API Key" if is_search else f"{display} Fetch API Key"
    return DaltonDeploymentFieldSpec(
        name=env_key,
        group=group,
        provider=provider_name,
        section="web_search",
        label_zh=label_zh,
        label_en=label_en,
        secret=True,
        credential_group=provider_name,
        input_kind="secret",
        owner=WebProviderOwner(provider=provider_name),
        profiles=ALL_PROFILES,
        requires_restart="next_turn" if is_search else "none",
        test_kind=None,
        batch=2,
    )


def iter_all_web_provider_field_specs(
    *,
    active_providers: Mapping[str, Any] | None = None,
    base_providers: Mapping[str, Any] | None = None,
) -> tuple[DaltonDeploymentFieldSpec, ...]:
    """Derive Class c web search & fetch field specs dynamically from ``get_web_providers()`` (§2.1, 4g).

    Reads active providers from ``src.tools.web.manifest.get_web_providers()`` in manifest order
    and appends any base-manifest providers omitted by runtime overrides so disabled providers
    stay recognizable for ``422 owner_disabled`` validation, runtime export pausing, and DB row
    retention. If the web manifest fails to load, logs a warning and returns ``()`` so other
    deployment settings stay unaffected. Providers sharing an LLM catalog env key (such as
    ``deepseek`` or ``gemini_grounding``) remain owned by Class d LLM provider specs.
    """
    if active_providers is None or base_providers is None:
        loaded = _safe_web_providers()
        if active_providers is None:
            active_providers = loaded.active
        if base_providers is None:
            base_providers = loaded.base

    llm_env_keys = frozenset(get_catalog_llm_secret_env_names())

    ordered_items: list[tuple[str, Any]] = list(active_providers.items())
    seen_providers = {name for name, _ in ordered_items}
    for name, spec in base_providers.items():
        if name not in seen_providers:
            seen_providers.add(name)
            ordered_items.append((name, spec))

    specs: list[DaltonDeploymentFieldSpec] = []
    seen_env_keys: set[str] = set()
    for provider_name, provider_spec in ordered_items:
        env_key = getattr(provider_spec, "env_key", None)
        if not isinstance(env_key, str) or not env_key.strip():
            continue
        cleaned_key = env_key.strip()
        if cleaned_key in llm_env_keys or cleaned_key in seen_env_keys:
            continue
        seen_env_keys.add(cleaned_key)
        specs.append(_build_web_provider_field_spec(provider_name, provider_spec))
    return tuple(specs)


def iter_active_web_provider_field_specs(
    env_view: Mapping[str, str] | None = None,
    *,
    profile: DeploymentProfile | None = None,
) -> tuple[DaltonDeploymentFieldSpec, ...]:
    """Return Class c web search & fetch field specs for currently enabled web providers (§2.1)."""
    web_res = _safe_web_providers()
    return tuple(
        spec
        for spec in iter_all_web_provider_field_specs(
            active_providers=web_res.active,
            base_providers=web_res.base,
        )
        if _is_field_owner_enabled_with_context(
            spec.owner,
            env_view,
            profile=profile,
            active_web_providers=web_res.active,
        )
    )


def iter_all_plugin_deployment_field_specs(
    *,
    plugin_blueprints: Sequence[Any] | None = None,
    active_web_providers: Mapping[str, Any] | None = None,
    base_web_providers: Mapping[str, Any] | None = None,
    web_manifest_loaded: bool | None = None,
) -> tuple[DaltonDeploymentFieldSpec, ...]:
    """Derive Class c plugin credential field specs from bundled plugin ``deployment_blueprints`` (§2.1, 4g).

    Aggregates all ``deployment_blueprints`` declared across discovered bundled plugins
    (including capability-disabled ones so ``PUT``/``/test`` return ``422 owner_disabled`` and
    runtime export pauses cleanly while preserving saved DB rows). Keys declared in the web
    manifest (such as ``FIRECRAWL_API_KEY``'s web-provider pool) or Class d LLM providers stay
    owned by those specialized catalogs without duplication. When the web manifest fails to
    parse (``web_manifest_loaded=False``), ``FIRECRAWL_API_KEY`` is withheld together with
    web search rows; when the web manifest loads cleanly without Firecrawl, its plugin
    declaration still renders as the pooled ``firecrawl_keys`` row via
    ``_PLUGIN_BLUEPRINT_FIELD_OVERLAYS`` and never degrades to a plain scalar field.
    """
    if active_web_providers is None or base_web_providers is None or web_manifest_loaded is None:
        loaded_web = _safe_web_providers()
        if active_web_providers is None:
            active_web_providers = loaded_web.active
        if base_web_providers is None:
            base_web_providers = loaded_web.base
        if web_manifest_loaded is None:
            web_manifest_loaded = loaded_web.loaded
    declared_web_env_keys = {
        env_key.strip()
        for providers in (active_web_providers, base_web_providers)
        for spec in providers.values()
        if isinstance((env_key := getattr(spec, "env_key", None)), str) and env_key.strip()
    }
    llm_env_keys = frozenset(get_catalog_llm_secret_env_names())
    entries = (
        _scoped_plugin_blueprints()
        if plugin_blueprints is None
        else plugin_blueprints
    )

    first_blueprint: dict[str, Any] = {}
    declaring_plugins: dict[str, list[str]] = {}
    declaring_servers: dict[str, list[tuple[str, str]]] = {}
    for entry in entries:
        key = entry.blueprint.name
        if key in declared_web_env_keys or key in llm_env_keys:
            continue
        if not web_manifest_loaded and key == FIRECRAWL_API_KEY:
            continue
        pair = (entry.plugin_name, entry.server_name)
        if key not in first_blueprint:
            first_blueprint[key] = entry.blueprint
            declaring_plugins[key] = [entry.plugin_name]
            declaring_servers[key] = [pair]
        else:
            if entry.plugin_name not in declaring_plugins[key]:
                declaring_plugins[key].append(entry.plugin_name)
            if pair not in declaring_servers[key]:
                declaring_servers[key].append(pair)

    specs: list[DaltonDeploymentFieldSpec] = []
    for key, bp in first_blueprint.items():
        plugins = tuple(declaring_plugins[key])
        servers = tuple(declaring_servers[key])
        overlay = _PLUGIN_BLUEPRINT_FIELD_OVERLAYS.get(key)
        if overlay is not None:
            specs.append(
                DaltonDeploymentFieldSpec(
                    name=key,
                    group=overlay.group,
                    provider=overlay.provider,
                    section=overlay.section,
                    label_zh=overlay.label_zh,
                    label_en=overlay.label_en,
                    secret=overlay.secret,
                    credential_group=overlay.credential_group,
                    input_kind=overlay.input_kind,
                    owner=PluginOwner(plugins=plugins, servers=servers),
                    profiles=ALL_PROFILES,
                    requires_restart=overlay.requires_restart,
                    test_kind=overlay.test_kind,
                    batch=overlay.batch,
                )
            )
        else:
            specs.append(
                DaltonDeploymentFieldSpec(
                    name=key,
                    group="plugin",
                    provider=plugins[0],
                    section="market_sec",
                    label_zh=bp.label,
                    label_en=bp.label,
                    secret=True,
                    credential_group=None,
                    input_kind="secret",
                    owner=PluginOwner(plugins=plugins, servers=servers),
                    profiles=ALL_PROFILES,
                    requires_restart="sandbox_hint",
                    test_kind=None,
                    batch=2,
                )
            )
    return tuple(specs)


def iter_active_plugin_deployment_field_specs(
    env_view: Mapping[str, str] | None = None,
    *,
    profile: DeploymentProfile | None = None,
) -> tuple[DaltonDeploymentFieldSpec, ...]:
    """Return Class c plugin field specs for currently enabled bundled plugins (§2.1)."""
    with catalog_eval_scope():
        plugin_blueprints = _scoped_plugin_blueprints()
        web_res = _safe_web_providers()
        enabled_mcp_names = _safe_enabled_mcp_server_names()
        return tuple(
            spec
            for spec in iter_all_plugin_deployment_field_specs(
                plugin_blueprints=plugin_blueprints,
                active_web_providers=web_res.active,
                base_web_providers=web_res.base,
                web_manifest_loaded=web_res.loaded,
            )
            if _is_field_owner_enabled_with_context(
                spec.owner,
                env_view,
                profile=profile,
                plugin_blueprints=plugin_blueprints,
                active_web_providers=web_res.active,
                enabled_mcp_names=enabled_mcp_names,
            )
        )


def _is_plugin_owner_enabled(
    owner: PluginOwner,
    env_view: Mapping[str, str],
    *,
    profile: DeploymentProfile,
    plugin_blueprints: Sequence[Any] | None = None,
    enabled_mcp_names: frozenset[str] | None = None,
    check_mcp_config: bool = True,
) -> bool:
    """Return True iff at least one owning plugin and declaring MCP server is enabled."""
    if not owner.plugins:
        return False

    from src.dalton.capabilities import (
        is_bundled_plugin_enabled_by_capability,
        is_mcp_server_enabled_by_capability,
    )

    entries = (
        _scoped_plugin_blueprints()
        if plugin_blueprints is None
        else plugin_blueprints
    )
    discovered_plugins: set[str] = set()
    servers_by_plugin: dict[str, set[str]] = {}
    for entry in entries:
        norm_plugin = _normalize_plugin_name(entry.plugin_name)
        norm_dir = _normalize_plugin_name(getattr(entry, "bundle_dir_name", ""))
        if norm_plugin:
            discovered_plugins.add(norm_plugin)
            servers_by_plugin.setdefault(norm_plugin, set()).add(entry.server_name)
        if norm_dir:
            discovered_plugins.add(norm_dir)
            servers_by_plugin.setdefault(norm_dir, set()).add(entry.server_name)

    resolved_mcp_names: frozenset[str] | None = None
    if check_mcp_config:
        resolved_mcp_names = (
            _safe_enabled_mcp_server_names()
            if enabled_mcp_names is None
            else enabled_mcp_names
        )

    def _server_mcp_enabled(srv_name: str) -> bool:
        if not check_mcp_config or resolved_mcp_names is None:
            return True
        return srv_name in resolved_mcp_names

    if owner.servers:
        for plugin_name, server_name in owner.servers:
            norm = _normalize_plugin_name(plugin_name)
            if norm not in discovered_plugins:
                continue
            if server_name not in servers_by_plugin.get(norm, ()):
                continue
            if not is_bundled_plugin_enabled_by_capability(
                plugin_name, profile=profile, environ=env_view
            ):
                continue
            if not is_mcp_server_enabled_by_capability(
                server_name, profile=profile, environ=env_view
            ):
                continue
            if not _server_mcp_enabled(server_name):
                continue
            return True
        return False

    for plugin_name in owner.plugins:
        norm = _normalize_plugin_name(plugin_name)
        if norm not in discovered_plugins:
            continue
        if not is_bundled_plugin_enabled_by_capability(
            plugin_name, profile=profile, environ=env_view
        ):
            continue
        candidate_servers = servers_by_plugin.get(norm)
        if candidate_servers and not any(
            is_mcp_server_enabled_by_capability(srv, profile=profile, environ=env_view)
            and _server_mcp_enabled(srv)
            for srv in candidate_servers
        ):
            continue
        return True
    return False


def __getattr__(name: str) -> Any:
    """Lazily expose compatibility snapshot ``BATCH2_FIELD_SPECS`` without import-time manifest I/O."""
    if name == "BATCH2_FIELD_SPECS":
        with catalog_eval_scope():
            plugin_blueprints = _scoped_plugin_blueprints()
            web_res = _safe_web_providers()
            return (
                *iter_all_plugin_deployment_field_specs(
                    plugin_blueprints=plugin_blueprints,
                    active_web_providers=web_res.active,
                    base_web_providers=web_res.base,
                    web_manifest_loaded=web_res.loaded,
                ),
                *iter_all_web_provider_field_specs(
                    active_providers=web_res.active,
                    base_providers=web_res.base,
                ),
                *BATCH2_STATIC_FIELD_SPECS,
            )
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def llm_credential_group_name(provider_id: str) -> str:
    """Return the canonical ``*_llm`` credential group slug for ``provider_id``."""
    return f"{provider_id.replace('-', '_')}_llm"


def _resolve_profile_from_env(
    env_view: Mapping[str, str] | None,
    profile: DeploymentProfile | None = None,
) -> DeploymentProfile:
    if profile is not None:
        return profile
    if env_view is None:
        return resolve_profile()
    app_env = env_view.get("APP_ENV") if "APP_ENV" in env_view else None
    dalton_profile = env_view.get("DALTON_PROFILE") if "DALTON_PROFILE" in env_view else None
    return resolve_profile(app_env=app_env, dalton_profile=dalton_profile)


def _disabled_providers_from_env(
    env_view: Mapping[str, str],
    *,
    profile: DeploymentProfile,
) -> frozenset[str]:
    raw = env_view.get(DALTON_DISABLED_PROVIDERS_KEY)
    if raw is not None:
        return frozenset(p.strip().lower() for p in raw.split(",") if p.strip())
    from src.dalton.settings import get_profile_dalton_config

    return frozenset(
        p.strip().lower()
        for p in get_profile_dalton_config(profile).models.disabled_providers
        if str(p).strip()
    )


def _is_eligible_llm_provider_info(info: Any) -> bool:
    if not isinstance(info, Mapping):
        return False
    if info.get("access_type") not in _LLM_ACCESS_TYPES:
        return False
    if info.get("catalog_defined") or info.get("platform"):
        return False
    return _is_valid_llm_env_key(info.get("env_key"))


def _build_llm_field_spec(
    provider_id: str,
    info: Mapping[str, Any],
) -> DaltonDeploymentFieldSpec:
    env_key = str(info["env_key"])
    display = str(info.get("display_name") or provider_id).strip()
    region = str(info.get("region") or "").strip().lower()
    if region == "cn" and "cn" not in display.lower():
        label_en = f"{display} (CN) API Key"
        label_zh = f"{display}（国内版）API 密钥"
    else:
        label_en = f"{display} API Key"
        label_zh = f"{display} API 密钥"
    group_name = llm_credential_group_name(provider_id)
    return DaltonDeploymentFieldSpec(
        name=env_key,
        group="llm",
        provider=provider_id,
        section="llm_embedding_asr",
        label_zh=label_zh,
        label_en=label_en,
        secret=True,
        credential_group=group_name,
        input_kind="secret",
        owner=LlmProviderOwner(provider=provider_id),
        profiles=ALL_PROFILES,
        requires_restart="none",
        test_kind=group_name,
        batch=4,
    )


def _build_llm_group_spec(spec: DaltonDeploymentFieldSpec) -> CredentialGroupSpec:
    assert spec.credential_group is not None
    extra_aliases = _LLM_PROVIDER_ENV_LOCK_ALIASES.get(spec.provider, ())
    env_lock_keys = (spec.name, *extra_aliases) if extra_aliases else ()
    return CredentialGroupSpec(
        group=spec.credential_group,
        keys=(spec.name,),
        pair_required=False,
        vault_fallback=False,
        env_lock_keys=env_lock_keys,
        batch=4,
    )


@dataclass(frozen=True)
class _CatalogLlmSpecsCache:
    """Process-local cache of derived LLM field/group specs keyed by in-memory ``ModelConfig``."""

    model_config: Any
    field_specs: tuple[DaltonDeploymentFieldSpec, ...]
    group_specs: Mapping[str, CredentialGroupSpec]
    group_field_specs: Mapping[str, DaltonDeploymentFieldSpec]


_catalog_llm_specs_cache: _CatalogLlmSpecsCache | None = None


def _is_llm_get_model_config_overridden(llm_cls: Any) -> bool:
    """Return True when a test replaced ``LLM.get_model_config`` with a custom stub/mock."""
    method = getattr(llm_cls, "get_model_config", None)
    func = getattr(method, "__func__", None)
    if func is None:
        return True
    return (
        getattr(func, "__module__", None) != "src.llms.llm"
        or getattr(func, "__qualname__", None) != "LLM.get_model_config"
    )


def get_in_memory_model_config() -> Any:
    """Return the worker's in-memory ``ModelConfig`` with zero DB connections or PG queries.

    Uses the process-local compiled catalog cache (updated on prewarm and every
    ``cache_compiled_catalog`` refresh), falling back to a DB-free local manifest
    compilation (``allow_db=False``). Only invokes ``LLM.get_model_config()`` when
    a unit test explicitly monkeypatched it or enabled a disk-overlay test hook.
    """
    from src.dalton.llm.overlay import (
        _has_disk_overlay_test_override,
        _in_upstream_raw_manifest_test,
    )
    from src.dalton.services.team_model_catalog.compiled import (
        get_cached_compiled_catalog_no_io,
        get_compiled_catalog_sync,
    )
    from src.llms.llm import LLM

    if (
        _is_llm_get_model_config_overridden(LLM)
        or _in_upstream_raw_manifest_test()
        or _has_disk_overlay_test_override()
    ):
        return LLM.get_model_config()

    cached = get_cached_compiled_catalog_no_io()
    if cached is not None and cached.model_config is not None:
        return cached.model_config
    if LLM._model_config is not None:
        return LLM._model_config
    return get_compiled_catalog_sync(allow_db=False).model_config


async def ensure_team_catalog_loaded_for_deployment_credentials() -> Any | None:
    """Ensure the worker's compiled team model catalog is synced asynchronously before Batch 4 checks.

    When the conversation DB pool is open:
    - refreshes or confirms the DB-backed compiled catalog asynchronously (zero sync PG I/O);
    - on transient DB failure, retains the last successful DB-backed catalog;
    - on cold-start DB failure (no prior DB catalog cached), raises so callers fail the request
      rather than falling back to the factory catalog and re-exposing delisted providers.
    """
    if DEFAULT_MAX_BATCH < 4:
        return None
    from src.dalton.database.team_model_catalog import is_conversation_db_pool_open
    from src.dalton.llm.overlay import (
        _has_disk_overlay_test_override,
        _in_upstream_raw_manifest_test,
    )
    from src.dalton.services.team_model_catalog.compiled import (
        get_compiled_catalog_async,
    )
    from src.llms.llm import LLM

    if (
        _is_llm_get_model_config_overridden(LLM)
        or _in_upstream_raw_manifest_test()
        or _has_disk_overlay_test_override()
    ):
        return None
    if not is_conversation_db_pool_open():
        return None
    return await get_compiled_catalog_async(fail_on_db_error=True)


async def try_ensure_team_catalog_loaded_for_deployment_credentials() -> tuple[Any | None, bool]:
    """Load the team model catalog asynchronously, isolating cold-start DB failures.

    Returns ``(compiled_or_none, catalog_available)``. When ``catalog_available``
    is ``False``, callers serve/save/probe all non-LLM fields normally while
    hiding/rejecting (503) catalog-dependent LLM provider fields instead of
    falling back to the factory catalog or failing the entire request with 500.
    """
    try:
        loaded = await ensure_team_catalog_loaded_for_deployment_credentials()
        return loaded, True
    except Exception as exc:
        logger.warning(
            "Team model catalog temporarily unavailable for deployment credentials (%s); "
            "serving non-LLM fields while gating catalog-dependent LLM fields",
            type(exc).__name__,
        )
        return None, False


def _derive_llm_specs_cache(model_config: Any) -> _CatalogLlmSpecsCache:
    flat = getattr(model_config, "flat_providers", None) or {}
    specs: list[DaltonDeploymentFieldSpec] = []
    group_specs: dict[str, CredentialGroupSpec] = {}
    group_field_specs: dict[str, DaltonDeploymentFieldSpec] = {}
    seen_env_keys: set[str] = set()
    for provider_id, info in flat.items():
        if not _is_eligible_llm_provider_info(info):
            continue
        if model_config.connection_of(provider_id) != provider_id:
            continue
        env_key = str(info["env_key"])
        if env_key in seen_env_keys:
            continue
        seen_env_keys.add(env_key)
        spec = _build_llm_field_spec(provider_id, info)
        specs.append(spec)
        if spec.credential_group and spec.credential_group not in group_specs:
            group_specs[spec.credential_group] = _build_llm_group_spec(spec)
            group_field_specs[spec.credential_group] = spec
    return _CatalogLlmSpecsCache(
        model_config=model_config,
        field_specs=tuple(specs),
        group_specs=MappingProxyType(group_specs),
        group_field_specs=MappingProxyType(group_field_specs),
    )


def refresh_catalog_llm_specs_cache(model_config: Any) -> _CatalogLlmSpecsCache:
    """Recompute and cache derived LLM field/group specs when the in-memory catalog refreshes."""
    global _catalog_llm_specs_cache
    cache = _derive_llm_specs_cache(model_config)
    _catalog_llm_specs_cache = cache
    return cache


def invalidate_catalog_llm_specs_cache() -> None:
    """Clear the process-local derived LLM field/group specs cache."""
    global _catalog_llm_specs_cache
    _catalog_llm_specs_cache = None


def _get_catalog_llm_specs_cache() -> _CatalogLlmSpecsCache:
    mc = get_in_memory_model_config()
    cached = _catalog_llm_specs_cache
    if cached is not None and cached.model_config is mc:
        return cached
    return refresh_catalog_llm_specs_cache(mc)


def iter_all_catalog_llm_field_specs() -> tuple[DaltonDeploymentFieldSpec, ...]:
    """Derive and cache field specs for eligible LLM providers from the in-memory ``ModelConfig``.

    Reads the worker's in-memory compiled model catalog (never opening a DB connection
    or querying PostgreSQL; updated when the catalog refreshes), skipping non-API/coding-plan,
    ``catalog_defined``, ``platform``, gateway route sub-providers (``connection_of(p) != p``),
    and duplicate ``env_key`` entries. Includes zero-visible-model providers so DB snapshot
    reads and ``422 owner_disabled`` validation recognize the full catalog.
    """
    return _get_catalog_llm_specs_cache().field_specs


def _is_llm_provider_active(
    provider_id: str,
    env_view: Mapping[str, str],
    *,
    profile: DeploymentProfile,
) -> bool:
    mc = get_in_memory_model_config()
    flat = mc.flat_providers or {}
    info = flat.get(provider_id)
    if not _is_eligible_llm_provider_info(info):
        return False

    disabled = _disabled_providers_from_env(env_view, profile=profile)

    def _provider_enabled(pid: str, pinfo: Mapping[str, Any]) -> bool:
        if pinfo.get("enabled") is False:
            return False
        if pid.lower() in disabled:
            return False
        parent = (mc.get_parent_provider(pid) or "").strip().lower()
        if parent and parent in disabled:
            return False
        return True

    if not _provider_enabled(provider_id, info):
        return False

    if mc.runs_manifest_models(provider_id):
        return True

    env_key = str(info["env_key"])
    for other_pid, other_info in flat.items():
        if other_pid == provider_id or not _is_eligible_llm_provider_info(other_info):
            continue
        if not _provider_enabled(other_pid, other_info):
            continue
        if mc.connection_of(other_pid) == provider_id and mc.runs_manifest_models(other_pid):
            return True
        if str(other_info["env_key"]) == env_key and mc.runs_manifest_models(other_pid):
            return True

    return False


def _has_channel_gateway_topology(
    env_view: Mapping[str, str],
    profile: DeploymentProfile,
) -> bool:
    """Return True when channel gateway topology is configured or active in baseline capabilities."""
    if _is_concrete_url_env(env_view.get("CHANNEL_GATEWAY_URL")):
        return True
    if CapabilityId.CHANNEL_GATEWAY in effective_capabilities(
        profile=profile, environ=env_view
    ):
        return True
    # Keep the master switch visible and writable when the deployment's baseline
    # (without explicit DALTON_CAP_CHANNEL_GATEWAY=false) has channel gateway
    # topology so an admin can toggle it off and back on again.
    env_without_override = {
        k: v for k, v in env_view.items() if k != DALTON_CAP_CHANNEL_GATEWAY_KEY
    }
    return CapabilityId.CHANNEL_GATEWAY in effective_capabilities(
        profile=profile, environ=env_without_override
    )


def _is_whisper_worker_active(
    env_view: Mapping[str, str],
    caps: frozenset[CapabilityId],
) -> bool:
    """Return True when the active transcription worker resolves to Whisper.

    Delegates directly to ``worker_registry.select_worker_adapter`` so admin
    visibility and backend owner checks match actual worker selection.
    """
    from src.dalton.transcription_service.worker_registry import (
        _has_builtin_seed_asr_script,
        select_worker_adapter,
    )

    builtin_seed_available = (
        CapabilityId.RESEARCHDATA_BRIDGE in caps and _has_builtin_seed_asr_script()
    )
    return (
        select_worker_adapter(
            environ=env_view,
            builtin_seed_available=builtin_seed_available,
        )
        == "whisper"
    )


def is_whisper_worker_eligible(
    env_view: Mapping[str, str] | None = None,
    *,
    profile: DeploymentProfile | None = None,
) -> bool:
    """Return True when this deployment's transcription worker resolves to Whisper.

    Evaluates worker eligibility independently of whether ``DALTON_CAP_TRANSCRIPTION``
    is currently toggled on so the admin UI can expand or hide the Whisper form
    accurately while editing capability drafts.
    """
    env = os.environ if env_view is None else env_view
    active_profile = _resolve_profile_from_env(env_view, profile=profile)
    caps = effective_capabilities(profile=active_profile, environ=env)
    return _is_whisper_worker_active(env, caps)


_EMBEDDING_SHARED_LLM_ENV_KEYS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "gemini": frozenset({GEMINI_API_KEY, GOOGLE_API_KEY}),
        "openai": frozenset({OPENAI_API_KEY}),
    }
)


def embedding_shared_llm_env_keys(
    env_view: Mapping[str, str] | None = None,
    *,
    profile: DeploymentProfile | None = None,
) -> frozenset[str]:
    """Return LLM provider env keys (and aliases) currently needed by active embeddings.

    When ``CONVERSATION_ARCHIVE`` is enabled and the resolved embedding provider
    uses a shared LLM provider key (``GEMINI_API_KEY`` / ``GOOGLE_API_KEY`` for
    Gemini, ``OPENAI_API_KEY`` for OpenAI), runtime export keeps those keys even
    if the corresponding chat LLM provider is disabled via ``DALTON_DISABLED_PROVIDERS``.
    """
    env = os.environ if env_view is None else env_view
    active_profile = _resolve_profile_from_env(env_view, profile=profile)
    caps = effective_capabilities(profile=active_profile, environ=env)
    if CapabilityId.CONVERSATION_ARCHIVE not in caps:
        return frozenset()

    from src.dalton.embeddings.config import (
        DEFAULT_EVERFLOW_PROVIDER,
        EmbeddingConfigError,
        SUPPORTED_EMBEDDING_PROVIDERS,
        _infer_provider_from_model,
        resolve_embedding_config,
    )

    try:
        provider = resolve_embedding_config(profile=active_profile, environ=env).provider
    except EmbeddingConfigError:
        env_provider = str(env.get(DALTON_EMBEDDING_PROVIDER_KEY) or "").strip().lower()
        env_model = str(env.get(DALTON_EMBEDDING_MODEL_KEY) or "").strip()
        if env_provider in SUPPORTED_EMBEDDING_PROVIDERS:
            provider = env_provider
        elif env_model and _infer_provider_from_model(env_model):
            provider = _infer_provider_from_model(env_model) or DEFAULT_EVERFLOW_PROVIDER
        elif active_profile is DeploymentProfile.EVERFLOW:
            provider = DEFAULT_EVERFLOW_PROVIDER
        else:
            has_openai = bool(str(env.get(OPENAI_API_KEY) or "").strip())
            has_gemini = bool(
                str(env.get(GEMINI_API_KEY) or env.get(GOOGLE_API_KEY) or "").strip()
            )
            provider = "gemini" if (has_gemini and not has_openai) else "openai"
    return _EMBEDDING_SHARED_LLM_ENV_KEYS.get(provider, frozenset())


def catalog_dependent_llm_env_names() -> frozenset[str]:
    """Return all catalog-dependent Class d LLM API key names and compat env-lock aliases."""
    aliases = {
        alias
        for group_aliases in _LLM_PROVIDER_ENV_LOCK_ALIASES.values()
        for alias in group_aliases
    }
    return (
        frozenset(all_catalog_llm_secret_env_names())
        | frozenset(BATCH4_LLM_SECRET_ENV_NAMES)
        | aliases
    )


def _page_toggleable_capability_ids(
    *,
    profile: DeploymentProfile | None = None,
    max_batch: int | None = None,
) -> frozenset[CapabilityId]:
    """Return capabilities whose ``DALTON_CAP_*`` switch is managed on this page."""
    from src.dalton.capabilities import CAPABILITY_SPECS

    eff_batch = DEFAULT_MAX_BATCH if max_batch is None else max_batch
    registered_names = {
        spec.name
        for spec in _ACTIVE_FIELD_SPECS
        if spec.batch <= eff_batch
        and (profile is None or profile in spec.profiles)
    }
    return frozenset(
        cap_id
        for cap_id, cap_spec in CAPABILITY_SPECS.items()
        if cap_spec.env_var in registered_names
    )


def _is_field_owner_enabled_with_context(
    owner: CredentialOwner,
    env_view: Mapping[str, str] | None = None,
    *,
    profile: DeploymentProfile | None = None,
    plugin_blueprints: Sequence[Any] | None = None,
    active_web_providers: Mapping[str, Any] | None = None,
    enabled_mcp_names: frozenset[str] | None = None,
    check_mcp_config: bool = True,
) -> bool:
    """Evaluate owner enablement reusing per-call manifest/config snapshots when supplied."""
    env = os.environ if env_view is None else env_view
    active_profile = _resolve_profile_from_env(env_view, profile=profile)

    if isinstance(owner, PlatformOwner):
        if owner.predicate is None:
            return True
        if owner.predicate == "local_auth":
            raw_mode = env.get("DALTON_AUTH_MODE")
            if raw_mode is not None and raw_mode.strip():
                auth_mode = raw_mode.strip().lower()
            else:
                auth_mode = "local" if active_profile is DeploymentProfile.CORE else "oss"
            return auth_mode == "local"
        if owner.predicate == "channel_gateway_topology":
            return _has_channel_gateway_topology(env, active_profile)
        return False

    if isinstance(owner, CapabilityOwner):
        caps = effective_capabilities(profile=active_profile, environ=env)
        if not any(cap in caps for cap in owner.capabilities):
            return False
        if owner.predicate == "whisper_worker":
            return _is_whisper_worker_active(env, caps)
        return True

    if isinstance(owner, PluginOwner):
        return _is_plugin_owner_enabled(
            owner,
            env,
            profile=active_profile,
            plugin_blueprints=plugin_blueprints,
            enabled_mcp_names=enabled_mcp_names,
            check_mcp_config=check_mcp_config,
        )

    if isinstance(owner, WebProviderOwner):
        if active_web_providers is None:
            active_web_providers = _safe_web_providers().active
        web_spec = active_web_providers.get(owner.provider)
        return web_spec is not None and bool(getattr(web_spec, "env_key", None))

    if isinstance(owner, LlmProviderOwner):
        return _is_llm_provider_active(owner.provider, env, profile=active_profile)

    raise TypeError(f"Unsupported CredentialOwner: {owner!r}")


def is_field_owner_enabled(
    owner: CredentialOwner,
    env_view: Mapping[str, str] | None = None,
    *,
    profile: DeploymentProfile | None = None,
    check_mcp_config: bool = True,
) -> bool:
    """Single authoritative owner-enablement evaluator shared across Core and Everflow (§2.1)."""
    return _is_field_owner_enabled_with_context(
        owner,
        env_view,
        profile=profile,
        check_mcp_config=check_mcp_config,
    )


def is_owner_filter_active(
    spec: DaltonDeploymentFieldSpec,
    *,
    profile: DeploymentProfile | None = None,
    max_batch: int | None = None,
) -> bool:
    """Return True when declarative ``owner`` filtering is enforced for ``spec``.

    For ``CapabilityOwner``, filtering applies when every owning capability has
    a corresponding ``DALTON_CAP_*`` switch on this page and participates in
    credential gating. Personal connector credentials (``google_oauth`` and
    ``feishu_event``) stay unfiltered regardless of the 4 personal connector
    capability switches so administrators can maintain and probe credentials
    independently of member access, and ``feishu_app`` stays unfiltered while
    ``FEISHU_DOCS`` is managed outside this page.
    """
    if spec.batch < OWNER_FILTER_MIN_BATCH:
        return False
    if isinstance(spec.owner, CapabilityOwner):
        toggleable = (
            _page_toggleable_capability_ids(
                profile=profile,
                max_batch=max_batch,
            )
            - _UNFILTERED_CREDENTIAL_OWNER_CAPABILITIES
        )
        if not spec.owner.capabilities or not all(
            cap in toggleable for cap in spec.owner.capabilities
        ):
            return False
    return True


def iter_active_llm_field_specs(
    env_view: Mapping[str, str] | None = None,
    *,
    profile: DeploymentProfile | None = None,
) -> tuple[DaltonDeploymentFieldSpec, ...]:
    """Return dynamic Batch 4 LLM field specs for currently active model-catalog providers (§2.1)."""
    return tuple(
        spec
        for spec in iter_all_catalog_llm_field_specs()
        if is_field_owner_enabled(spec.owner, env_view, profile=profile)
    )


def all_catalog_llm_secret_env_names() -> tuple[str, ...]:
    """Return the cached full LLM API key env-name tuple (zero DB or ``LLM.get_model_config`` I/O)."""
    return get_catalog_llm_secret_env_names()


def resolve_llm_probe_target(target: str) -> tuple[str, str] | None:
    """Resolve a dynamic ``*_llm`` probe target to ``(provider_slug, api_key_env_name)``."""
    if not isinstance(target, str) or not target.endswith("_llm"):
        return None
    spec = _get_catalog_llm_specs_cache().group_field_specs.get(target)
    if spec is not None and spec.test_kind == target:
        return (spec.provider, spec.name)
    return None


def get_field_specs(
    *,
    profile: DeploymentProfile | None = None,
    max_batch: int | None = None,
    env_view: Mapping[str, str] | None = None,
    only_enabled: bool = False,
    include_inactive_llm: bool = False,
    include_llm: bool = True,
) -> tuple[DaltonDeploymentFieldSpec, ...]:
    """Return registered field specs filtered by batch, profile, and optional owner state."""
    eff_batch = DEFAULT_MAX_BATCH if max_batch is None else max_batch
    specs: list[DaltonDeploymentFieldSpec] = []
    seen: set[str] = set()

    with catalog_eval_scope():
        plugin_blueprints: Sequence[Any] | None = None
        web_res: _WebProvidersLoadResult | None = None

        for s in _ACTIVE_FIELD_SPECS:
            if s.batch == 1 and s.batch <= eff_batch and s.name not in seen:
                seen.add(s.name)
                specs.append(s)

        if eff_batch >= 2:
            plugin_blueprints = _scoped_plugin_blueprints()
            web_res = _safe_web_providers()
            for s in iter_all_plugin_deployment_field_specs(
                plugin_blueprints=plugin_blueprints,
                active_web_providers=web_res.active,
                base_web_providers=web_res.base,
                web_manifest_loaded=web_res.loaded,
            ):
                if s.batch <= eff_batch and s.name not in seen:
                    seen.add(s.name)
                    specs.append(s)
            for s in iter_all_web_provider_field_specs(
                active_providers=web_res.active,
                base_providers=web_res.base,
            ):
                if s.batch <= eff_batch and s.name not in seen:
                    seen.add(s.name)
                    specs.append(s)
            for s in _ACTIVE_FIELD_SPECS:
                if 2 <= s.batch <= min(eff_batch, 3) and s.name not in seen:
                    seen.add(s.name)
                    specs.append(s)

        if eff_batch >= 4:
            if include_llm:
                llm_specs = (
                    iter_all_catalog_llm_field_specs()
                    if include_inactive_llm
                    else iter_active_llm_field_specs(env_view, profile=profile)
                )
                for s in llm_specs:
                    if s.name not in seen:
                        seen.add(s.name)
                        specs.append(s)
            for s in _ACTIVE_FIELD_SPECS:
                if s.batch == 4 and s.name not in seen:
                    seen.add(s.name)
                    specs.append(s)

        if profile is not None:
            specs = [s for s in specs if profile in s.profiles]
        if only_enabled:
            enabled_mcp_names = (
                _safe_enabled_mcp_server_names()
                if any(isinstance(s.owner, PluginOwner) for s in specs)
                else None
            )
            specs = [
                s
                for s in specs
                if not is_owner_filter_active(s, profile=profile, max_batch=eff_batch)
                or _is_field_owner_enabled_with_context(
                    s.owner,
                    env_view,
                    profile=profile,
                    plugin_blueprints=plugin_blueprints,
                    active_web_providers=web_res.active if web_res is not None else None,
                    enabled_mcp_names=enabled_mcp_names,
                )
            ]
        return tuple(specs)


def get_field_spec(
    name: str,
    *,
    profile: DeploymentProfile | None = None,
    max_batch: int | None = None,
    include_inactive_llm: bool = False,
) -> DaltonDeploymentFieldSpec | None:
    """Return the field spec matching ``name`` for the requested profile and batch."""
    for spec in get_field_specs(
        profile=profile,
        max_batch=max_batch,
        include_inactive_llm=include_inactive_llm,
    ):
        if spec.name == name:
            return spec
    return None


def writable_field_names(
    *,
    profile: DeploymentProfile | None = None,
    max_batch: int | None = None,
    include_inactive_llm: bool = False,
) -> frozenset[str]:
    """Return the allowlisted scalar setting names writable via ``PUT.values`` for ``profile``.

    Excludes ``FIRECRAWL_API_KEY`` and ``FIRECRAWL_API_KEY_2..N``, which are written
    exclusively via ``PUT.key_pools.firecrawl_keys`` (§2.3).
    """
    active_profile = resolve_profile() if profile is None else profile
    return frozenset(
        spec.name
        for spec in get_field_specs(
            profile=active_profile,
            max_batch=max_batch,
            include_inactive_llm=include_inactive_llm,
        )
        if spec.input_kind != "secret_list" and not is_firecrawl_pool_key(spec.name)
    )


def allowed_db_setting_names(
    *,
    max_batch: int | None = None,
) -> frozenset[str]:
    """Return all DB setting row names active for ``batch <= eff_batch``.

    Used to filter persisted ``deployment_settings`` rows during snapshot load and
    ``environment.effective_values()`` so higher-batch rows stay silent when
    ``DEFAULT_MAX_BATCH`` is held at an earlier batch or rolled back (§2.1, §5.2.4).
    Always retains operator-only sandbox platform-secret namespace keys
    (``DAYTONA_SECRET_NAMESPACE``, ``E2B_SECRET_NAMESPACE``) without exposing them
    in the web UI or ``writable_field_names()``.
    """
    eff_batch = DEFAULT_MAX_BATCH if max_batch is None else max_batch
    names = {
        spec.name
        for spec in get_field_specs(max_batch=eff_batch, include_inactive_llm=True)
    }
    # Always retain every statically known credential-group key for active batches
    # (including Class c keys such as FMP_API_KEY, SEC_USER_AGENT, and web search/fetch
    # keys) so saved snapshot reads and get_credential_group() stay independent of
    # which plugins or manifests are bundled or enabled on the admin page.
    for grp in CREDENTIAL_GROUP_SPECS.values():
        if grp.batch <= eff_batch:
            names.update(grp.keys)
    names.update(SANDBOX_SECRET_NAMESPACE_KEYS)
    if eff_batch >= 2:
        names.update(FIRECRAWL_WEB_POOL_KEYS)
    return frozenset(names)


def extra_snapshot_env_names() -> tuple[str, ...]:
    """Return extra environment variable names to capture in ``setup_settings`` startup snapshot.

    Always captures all registered Dalton fields (across all batches, including all
    catalog LLM providers regardless of active status) and env-lock aliases (SEC aliases,
    ``APNS_PRIVATE_KEY_PATH``, ``GOOGLE_API_KEY``, ``DALTON_TRANSCRIPTION_ENABLED``)
    so ``.env`` locks and sandbox redaction stay complete (§2.1).
    """
    with catalog_eval_scope():
        plugin_blueprints = _scoped_plugin_blueprints()
        web_res = _safe_web_providers()
        ordered: list[str] = []
        seen: set[str] = set()
        for name in (
            *(spec.name for spec in _ACTIVE_FIELD_SPECS),
            *(
                spec.name
                for spec in iter_all_plugin_deployment_field_specs(
                    plugin_blueprints=plugin_blueprints,
                    active_web_providers=web_res.active,
                    base_web_providers=web_res.base,
                    web_manifest_loaded=web_res.loaded,
                )
            ),
            *(
                spec.name
                for spec in iter_all_web_provider_field_specs(
                    active_providers=web_res.active,
                    base_providers=web_res.base,
                )
            ),
            *(
                key
                for grp in CREDENTIAL_GROUP_SPECS.values()
                for key in (*grp.keys, *grp.lock_keys)
            ),
            *all_catalog_llm_secret_env_names(),
            *SEC_IDENTITY_ENV_KEYS,
            *FIRECRAWL_WEB_POOL_KEYS,
            APNS_PRIVATE_KEY_PATH_KEY,
            *BATCH4_ENV_LOCK_ALIASES,
        ):
            if name not in seen:
                seen.add(name)
                ordered.append(name)
        return tuple(ordered)


def _dynamic_class_c_group_specs() -> dict[str, CredentialGroupSpec]:
    """Derive single-key ``CredentialGroupSpec`` entries for dynamic web/plugin fields not in static specs."""
    with catalog_eval_scope():
        plugin_blueprints = _scoped_plugin_blueprints()
        web_res = _safe_web_providers()
        dynamic: dict[str, CredentialGroupSpec] = {}
        for field in (
            *iter_all_plugin_deployment_field_specs(
                plugin_blueprints=plugin_blueprints,
                active_web_providers=web_res.active,
                base_web_providers=web_res.base,
                web_manifest_loaded=web_res.loaded,
            ),
            *iter_all_web_provider_field_specs(
                active_providers=web_res.active,
                base_providers=web_res.base,
            ),
        ):
            if not field.credential_group:
                continue
            if field.credential_group in CREDENTIAL_GROUP_SPECS or field.credential_group in dynamic:
                continue
            dynamic[field.credential_group] = CredentialGroupSpec(
                group=field.credential_group,
                keys=(field.name,),
                pair_required=False,
                vault_fallback=False,
                batch=field.batch,
            )
        return dynamic


def iter_credential_group_specs(
    *,
    max_batch: int | None = None,
) -> dict[str, CredentialGroupSpec]:
    """Return static and dynamic (Class c web/plugin + Class d ``*_llm``) credential group specs."""
    if max_batch is None:
        groups = dict(CREDENTIAL_GROUP_SPECS)
        for group_name, spec in _dynamic_class_c_group_specs().items():
            if group_name not in groups:
                groups[group_name] = spec
        for group_name, spec in _get_catalog_llm_specs_cache().group_specs.items():
            if group_name not in groups:
                groups[group_name] = spec
        return groups
    groups = {
        group_name: spec
        for group_name, spec in CREDENTIAL_GROUP_SPECS.items()
        if spec.batch <= max_batch
    }
    if max_batch >= 2:
        for group_name, spec in _dynamic_class_c_group_specs().items():
            if spec.batch <= max_batch and group_name not in groups:
                groups[group_name] = spec
    if max_batch >= 4:
        for group_name, spec in _get_catalog_llm_specs_cache().group_specs.items():
            if group_name not in groups:
                groups[group_name] = spec
    return groups


def get_credential_group_spec(group: str) -> CredentialGroupSpec | None:
    """Return the group specification for ``group`` (static or dynamic Class c / Class d), or ``None``."""
    static = CREDENTIAL_GROUP_SPECS.get(group)
    if static is not None:
        return static
    if isinstance(group, str) and group.endswith("_llm"):
        return _get_catalog_llm_specs_cache().group_specs.get(group)
    if isinstance(group, str):
        return _dynamic_class_c_group_specs().get(group)
    return None


def group_keys(group: str) -> tuple[str, ...]:
    """Return the ordered environment variable keys belonging to ``group``."""
    spec = get_credential_group_spec(group)
    if spec is None:
        raise ValueError(f"Unknown credential group: {group!r}")
    return spec.keys


def group_lock_keys(group: str) -> tuple[str, ...]:
    """Return all environment variable keys that lock ``group`` as ``source='env'``."""
    spec = get_credential_group_spec(group)
    if spec is None:
        raise ValueError(f"Unknown credential group: {group!r}")
    return spec.lock_keys


def group_for_key(name: str) -> str | None:
    """Return the ``credential_group`` owning ``name``, or ``None`` for standalone keys."""
    if is_firecrawl_pool_key(name):
        return "firecrawl_keys"
    for group_name, spec in CREDENTIAL_GROUP_SPECS.items():
        if name in spec.keys or name in spec.lock_keys:
            return group_name
    with catalog_eval_scope():
        plugin_blueprints = _scoped_plugin_blueprints()
        web_res = _safe_web_providers()
        for field in (
            *_ACTIVE_FIELD_SPECS,
            *iter_all_plugin_deployment_field_specs(
                plugin_blueprints=plugin_blueprints,
                active_web_providers=web_res.active,
                base_web_providers=web_res.base,
                web_manifest_loaded=web_res.loaded,
            ),
            *iter_all_web_provider_field_specs(
                active_providers=web_res.active,
                base_providers=web_res.base,
            ),
        ):
            if field.name == name:
                return field.credential_group
    if DEFAULT_MAX_BATCH >= 4:
        for group_name, spec in _get_catalog_llm_specs_cache().group_specs.items():
            if name in spec.keys or name in spec.lock_keys:
                return group_name
    return None


def secret_field_names() -> frozenset[str]:
    """Return all registered field names marked ``secret=True`` (including plugin, web, LLM, and Firecrawl pool keys)."""
    static_class_c_secrets = frozenset(
        key for key, overlay in _PLUGIN_BLUEPRINT_FIELD_OVERLAYS.items() if overlay.secret
    ) | frozenset(
        {
            TAVILY_API_KEY,
            SERPER_API_KEY,
            EXA_API_KEY,
            BOCHA_API_KEY,
            PARALLEL_API_KEY,
            FIRECRAWL_API_KEY,
        }
    )
    with catalog_eval_scope():
        plugin_blueprints = _scoped_plugin_blueprints()
        web_res = _safe_web_providers()
        return (
            frozenset(spec.name for spec in _ACTIVE_FIELD_SPECS if spec.secret)
            | frozenset(
                spec.name
                for spec in iter_all_plugin_deployment_field_specs(
                    plugin_blueprints=plugin_blueprints,
                    active_web_providers=web_res.active,
                    base_web_providers=web_res.base,
                    web_manifest_loaded=web_res.loaded,
                )
                if spec.secret
            )
            | frozenset(
                spec.name
                for spec in iter_all_web_provider_field_specs(
                    active_providers=web_res.active,
                    base_providers=web_res.base,
                )
                if spec.secret
            )
            | static_class_c_secrets
            | frozenset(all_catalog_llm_secret_env_names())
            | frozenset(FIRECRAWL_WEB_POOL_KEYS)
        )


def merge_dalton_key_specs(base_specs: Sequence[KeySpec]) -> tuple[KeySpec, ...]:
    """Merge Dalton field specs into upstream ``KeySpec`` tuples without re-entering ``key_specs()``.

    When Dalton mode is disabled, returns ``tuple(base_specs)`` unchanged so upstream
    OSS deployments keep their exact catalog. When enabled, projects each active
    ``DaltonDeploymentFieldSpec`` with ``batch <= DEFAULT_MAX_BATCH`` (including all
    catalog LLM providers when ``DEFAULT_MAX_BATCH >= 4`` so runtime-enabled providers
    export immediately) to ``KeySpec(name, group, provider)`` (plus ``FIRECRAWL_API_KEY_2..16``
    when ``DEFAULT_MAX_BATCH >= 2``) and deduplicates by ``name`` preserving first-seen order.
    ``SANDBOX_PROVIDER`` is managed by ``setup_settings`` as ``PROVIDER_SETTING`` and
    kept out of ``KeySpec`` to preserve upstream allowlist invariants.
    """
    from src.dalton.settings import is_dalton_enabled

    merged: list[KeySpec] = []
    seen: set[str] = set()
    for spec in base_specs:
        if spec.name in seen:
            continue
        seen.add(spec.name)
        merged.append(spec)

    if not is_dalton_enabled():
        return tuple(merged)

    from src.server.services.setup_settings.catalog import KeySpec as _KeySpec

    eff_batch = DEFAULT_MAX_BATCH
    for field in get_field_specs(max_batch=eff_batch, include_inactive_llm=True):
        if field.name == SANDBOX_PROVIDER_KEY or field.name in seen:
            continue
        seen.add(field.name)
        merged.append(
            _KeySpec(name=field.name, group=field.group, provider=field.provider)
        )

    if eff_batch >= 2:
        for slot_key in FIRECRAWL_WEB_POOL_KEYS[1:]:
            if slot_key in seen:
                continue
            seen.add(slot_key)
            merged.append(_KeySpec(name=slot_key, group="fetch", provider="firecrawl"))

    return tuple(merged)
