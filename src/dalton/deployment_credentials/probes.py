"""Real-endpoint credential probes for deployment-level integrations (§3.2, §5.2.1).

Distinguishes network reachability from client credential validity without ever
logging, caching, or returning secrets or issued access tokens:
- Batch 1: ``google_oauth``, ``feishu_app``.
- Batch 2 (10 targets): 9 vendor-key probes reusing ``setup_settings/key_test.py``
  endpoint specs (``fmp``, ``tavily``, ``serper``, ``exa``, ``bocha``, ``parallel``,
  ``firecrawl_keys``, ``daytona``, ``e2b``) with response-body checks for ``fmp``
  and ``bocha`` + revision-fenced ``firecrawl_keys`` slot probing, plus
  ``plugin_marketplace`` with pure-HTTPS validation, ``pin_public_url``, single-revision
  binding, and hostname-only error logging.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote, urlsplit

import httpx
import httpx2

from src.dalton.deployment_credentials import catalog as dc_catalog
from src.dalton.deployment_credentials.catalog import (
    ANTHROPIC_API_KEY,
    ANTHROPIC_API_URL_KEY,
    ANTHROPIC_BASE_URL_KEY,
    CEREBRAS_API_KEY,
    DALTON_DISCORD_APPLICATION_ID_KEY,
    DALTON_DISCORD_BOT_TOKEN_KEY,
    DALTON_EMBED_MAX_CONCURRENCY_KEY,
    DALTON_EMBEDDING_API_KEY,
    DALTON_EMBEDDING_BASE_URL_KEY,
    DALTON_EMBEDDING_DIMENSIONS_KEY,
    DALTON_EMBEDDING_PROVIDER_KEY,
    DALTON_EMBEDDING_TASK_TYPE_DOC_KEY,
    DALTON_EMBEDDING_TASK_TYPE_QUERY_KEY,
    DALTON_WHISPER_ALLOW_NO_AUTH_KEY,
    DALTON_WHISPER_API_BASE_URL_KEY,
    DALTON_WHISPER_API_KEY,
    DASHSCOPE_API_KEY,
    DASHSCOPE_API_KEY_INT,
    DEEPSEEK_API_KEY,
    FEISHU_APP_ID_KEY,
    FEISHU_APP_SECRET_KEY,
    FIRECRAWL_API_KEY,
    GEMINI_API_KEY,
    GOOGLE_API_KEY,
    GOOGLE_OAUTH_CLIENT_ID_KEY,
    GOOGLE_OAUTH_CLIENT_SECRET_KEY,
    GROQ_API_KEY,
    MINIMAX_API_KEY,
    MINIMAX_CN_CODING_API_KEY,
    MINIMAX_CODING_API_KEY,
    MOONSHOT_API_KEY,
    MOONSHOT_CN_CODING_API_KEY,
    MOONSHOT_CODING_API_KEY,
    OPENAI_API_BASE_KEY,
    OPENAI_API_KEY,
    OPENAI_BASE_URL_KEY,
    OPENCODE_API_KEY,
    OPENROUTER_API_KEY,
    PLUGIN_MARKETPLACE_TOKEN_KEY,
    PLUGIN_MARKETPLACE_URL_KEY,
    VOLCENGINE_API_KEY,
    XAI_API_KEY,
    ZAI_API_KEY,
    ZAI_CN_API_KEY,
    ZAI_CN_CODING_API_KEY,
    ZAI_CODING_API_KEY,
    get_credential_group_spec,
    get_field_specs,
    group_keys,
    group_lock_keys,
)
from src.dalton.deployment_credentials.snapshot import (
    _validate_credential_value,
    marketplace_url_host,
    resolve_firecrawl_key_pool,
    validate_discord_application_id_value,
    validate_discord_bot_token_value,
)
from src.dalton.deployment_credentials.store import (
    _MAX_VALUE_LENGTH,
    DeploymentSettingConflictError,
    DeploymentSettingValidationError,
    is_official_openai_whisper_base_url,
    read_settings_snapshot,
    validate_endpoint_base_url,
    validate_marketplace_url,
    validate_marketplace_url_and_token,
)
from src.dalton.integrations.constants import (
    GOOGLE_OAUTH_CALLBACK_PATH,
    build_integration_redirect_uri,
)
from src.dalton.profile import DeploymentProfile, resolve_profile
from src.server.services.mcp_oauth.http import OAuthHopBlocked, pinned_stream_client
from src.server.services.plugins.fetch import forge_repository, normalize_forge_url
from src.server.services.setup_settings import environment as setup_env
from src.server.services.setup_settings.key_test import get_probe_spec
from src.server.utils.egress_guard import EgressBlockedError, pin_public_url

logger = logging.getLogger(__name__)

GOOGLE_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
FEISHU_TENANT_TOKEN_ENDPOINT = (
    "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
)
DISCORD_OAUTH_APPLICATION_ME_ENDPOINT = (
    "https://discord.com/api/v10/oauth2/applications/@me"
)
GOOGLE_PROBE_INVALID_CODE = "dalton_probe_invalid_code"
PROBE_TIMEOUT_SECONDS = 8.0
PROBE_TOTAL_TIMEOUT_SECONDS = 10.0
_MARKETPLACE_PROBE_MAX_BYTES = 1024 * 1024

ProbeTarget = Literal[
    "google_oauth",
    "feishu_app",
    "fmp",
    "tavily",
    "serper",
    "exa",
    "bocha",
    "parallel",
    "firecrawl_keys",
    "daytona",
    "e2b",
    "plugin_marketplace",
    "discord_bot",
    "anthropic_llm",
    "openai_llm",
    "gemini_llm",
    "deepseek_llm",
    "xai_llm",
    "z_ai_llm",
    "z_ai_coding_llm",
    "z_ai_cn_llm",
    "z_ai_cn_coding_llm",
    "minimax_llm",
    "minimax_coding_llm",
    "minimax_cn_coding_llm",
    "moonshot_llm",
    "moonshot_coding_llm",
    "moonshot_cn_coding_llm",
    "dashscope_llm",
    "dashscope_intl_llm",
    "volcengine_llm",
    "openrouter_llm",
    "opencode_go_llm",
    "groq_llm",
    "cerebras_llm",
    "embedding",
    "whisper_asr",
]
ProbeVerdict = Literal[
    "valid",
    "invalid_credentials",
    "network_error",
    "rate_limited",
    "format_invalid",
]

_FEISHU_SECRET_ERROR_CODES: frozenset[int] = frozenset(
    {10004, 10012, 10013, 20001, 20003, 20004}
)

_VENDOR_KEY_PROBE_MAP: dict[str, str] = {
    "fmp": "FMP_API_KEY",
    "tavily": "TAVILY_API_KEY",
    "serper": "SERPER_API_KEY",
    "exa": "EXA_API_KEY",
    "bocha": "BOCHA_API_KEY",
    "parallel": "PARALLEL_API_KEY",
    "firecrawl_keys": "FIRECRAWL_API_KEY",
    "daytona": "DAYTONA_API_KEY",
    "e2b": "E2B_API_KEY",
}

# Batch 4 LLM provider targets -> (manifest provider slug, API key env name, optional base URL env name).
_LLM_PROBE_PROVIDER_MAP: dict[str, tuple[str, str, str | None]] = {
    "anthropic_llm": ("anthropic", ANTHROPIC_API_KEY, ANTHROPIC_BASE_URL_KEY),
    "openai_llm": ("openai", OPENAI_API_KEY, OPENAI_BASE_URL_KEY),
    "gemini_llm": ("gemini", GEMINI_API_KEY, None),
    "deepseek_llm": ("deepseek", DEEPSEEK_API_KEY, None),
    "xai_llm": ("xai", XAI_API_KEY, None),
    "z_ai_llm": ("z-ai", ZAI_API_KEY, None),
    "z_ai_coding_llm": ("z-ai-coding", ZAI_CODING_API_KEY, None),
    "z_ai_cn_llm": ("z-ai-cn", ZAI_CN_API_KEY, None),
    "z_ai_cn_coding_llm": ("z-ai-cn-coding", ZAI_CN_CODING_API_KEY, None),
    "minimax_llm": ("minimax", MINIMAX_API_KEY, None),
    "minimax_coding_llm": ("minimax-coding", MINIMAX_CODING_API_KEY, None),
    "minimax_cn_coding_llm": ("minimax-cn-coding", MINIMAX_CN_CODING_API_KEY, None),
    "moonshot_llm": ("moonshot", MOONSHOT_API_KEY, None),
    "moonshot_coding_llm": ("moonshot-coding", MOONSHOT_CODING_API_KEY, None),
    "moonshot_cn_coding_llm": ("moonshot-cn-coding", MOONSHOT_CN_CODING_API_KEY, None),
    "dashscope_llm": ("dashscope", DASHSCOPE_API_KEY, None),
    "dashscope_intl_llm": ("dashscope-intl", DASHSCOPE_API_KEY_INT, None),
    "volcengine_llm": ("volcengine", VOLCENGINE_API_KEY, None),
    "openrouter_llm": ("openrouter", OPENROUTER_API_KEY, None),
    "opencode_go_llm": ("opencode-go", OPENCODE_API_KEY, None),
    "groq_llm": ("groq", GROQ_API_KEY, None),
    "cerebras_llm": ("cerebras", CEREBRAS_API_KEY, None),
}

_BATCH4_BASE_URL_DRAFT_KEYS: frozenset[str] = frozenset(
    {
        ANTHROPIC_BASE_URL_KEY,
        OPENAI_BASE_URL_KEY,
        DALTON_EMBEDDING_BASE_URL_KEY,
        DALTON_WHISPER_API_BASE_URL_KEY,
    }
)
GEMINI_EMBED_API_BASE = "https://generativelanguage.googleapis.com"


@dataclass(frozen=True)
class ProbeResult:
    """Structured probe result containing zero secrets or upstream tokens."""

    ok: bool
    network_reachable: bool
    credentials_valid: bool | None
    verdict: ProbeVerdict
    detail_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "network_reachable": self.network_reachable,
            "credentials_valid": self.credentials_valid,
            "verdict": self.verdict,
            "detail_code": self.detail_code,
        }


def create_probe_http_client() -> httpx.AsyncClient:
    """Build the default outbound HTTP client for fixed official vendor probes."""
    return httpx.AsyncClient(
        timeout=PROBE_TIMEOUT_SECONDS,
        follow_redirects=False,
    )


def _assert_probe_target_allowed(
    target: ProbeTarget,
    profile: DeploymentProfile,
) -> None:
    """Enforce shared ``DEFAULT_MAX_BATCH`` and ``profile`` visibility gates on probes (§2.1, §3.1)."""
    group_spec = get_credential_group_spec(target)
    if group_spec is None or group_spec.batch > dc_catalog.DEFAULT_MAX_BATCH:
        raise DeploymentSettingValidationError(
            [{"setting_name": "_unknown", "reason": "unknown_setting"}]
        )
    visible_targets = {
        spec.test_kind
        for spec in get_field_specs(profile=profile)
        if spec.test_kind is not None
    }
    if target not in visible_targets:
        raise DeploymentSettingValidationError(
            [{"setting_name": "_unknown", "reason": "unknown_setting"}]
        )


async def _resolve_existing_group_values(
    target: ProbeTarget,
    *,
    expected_revision: int | None = None,
    require_revision_on_saved: bool = False,
) -> dict[str, str]:
    """Resolve current effective values for ``target`` using ``env > saved > unset`` precedence.

    Enforces ``expected_revision`` against a single ``read_settings_snapshot()`` read
    when saved rows are consulted.
    """
    keys = group_keys(target)
    lock_keys = group_lock_keys(target)
    at_start = setup_env._snapshot()
    if any(setup_env.set_outside_app(k) for k in lock_keys):
        env_vals = {
            k: str(at_start[k]).strip()
            for k in keys
            if isinstance(at_start.get(k), str) and at_start[k].strip()
        }
        if target == "openai_llm":
            api_base = str(at_start.get(OPENAI_API_BASE_KEY) or "").strip()
            if api_base:
                env_vals[OPENAI_BASE_URL_KEY] = api_base
        elif target == "anthropic_llm":
            api_url = str(at_start.get(ANTHROPIC_API_URL_KEY) or "").strip()
            if api_url:
                env_vals[ANTHROPIC_BASE_URL_KEY] = api_url
        elif target == "gemini_llm" and GEMINI_API_KEY not in env_vals:
            google_key = str(at_start.get(GOOGLE_API_KEY) or "").strip()
            if google_key:
                env_vals[GEMINI_API_KEY] = google_key
        return env_vals

    current_revision, saved_rows = await read_settings_snapshot()
    if expected_revision is not None and expected_revision != current_revision:
        raise DeploymentSettingConflictError(
            "revision_conflict", current_revision=current_revision
        )
    if any(k in saved_rows for k in keys):
        if require_revision_on_saved and expected_revision is None:
            raise DeploymentSettingConflictError(
                "revision_conflict", current_revision=current_revision
            )
        return {k: saved_rows[k] for k in keys if k in saved_rows}

    return {}


def _validate_draft_values(
    target: ProbeTarget,
    draft_values: Mapping[str, Any],
) -> tuple[dict[str, str], set[str], ProbeResult | None]:
    """Validate optional draft inputs against ``target``'s allowlisted keys.

    Explicit ``None`` or blank-string entries record the key in ``cleared_keys``
    so probing follows the same draft-clearing semantics as ``PUT``. Unknown keys
    raise ``DeploymentSettingValidationError`` with ``_unknown`` so unrecognized
    names and raw values stay out of 422 responses.
    """
    if target == "firecrawl_keys":
        allowed = {FIRECRAWL_API_KEY}
    else:
        allowed = set(group_keys(target))
    unknown_errors: list[dict[str, str]] = []
    cleaned_draft: dict[str, str] = {}
    cleared_keys: set[str] = set()

    for key, raw in draft_values.items():
        if key not in allowed:
            unknown_errors.append({"setting_name": "_unknown", "reason": "unknown_setting"})
            continue
        if raw is None:
            cleared_keys.add(key)
            continue
        if key == DALTON_WHISPER_ALLOW_NO_AUTH_KEY:
            if isinstance(raw, bool):
                cleaned_draft[key] = "true" if raw else "false"
                continue
            if isinstance(raw, str):
                cleaned_bool = raw.strip().lower()
                if not cleaned_bool:
                    cleared_keys.add(key)
                    continue
                if cleaned_bool in ("true", "false"):
                    cleaned_draft[key] = cleaned_bool
                    continue
            return {}, set(), ProbeResult(
                ok=False,
                network_reachable=False,
                credentials_valid=None,
                verdict="format_invalid",
                detail_code="invalid_format",
            )
        if not isinstance(raw, str):
            return {}, set(), ProbeResult(
                ok=False,
                network_reachable=False,
                credentials_valid=None,
                verdict="format_invalid",
                detail_code="invalid_format",
            )
        stripped = raw.strip()
        if not stripped:
            cleared_keys.add(key)
            continue
        if len(stripped) > _MAX_VALUE_LENGTH:
            return {}, set(), ProbeResult(
                ok=False,
                network_reachable=False,
                credentials_valid=None,
                verdict="format_invalid",
                detail_code="value_too_long",
            )
        if key == PLUGIN_MARKETPLACE_URL_KEY:
            validated_url, url_err = validate_marketplace_url(stripped)
            if url_err is not None or validated_url is None:
                return {}, set(), ProbeResult(
                    ok=False,
                    network_reachable=False,
                    credentials_valid=None,
                    verdict="format_invalid",
                    detail_code=url_err or "invalid_marketplace_url",
                )
            cleaned_draft[key] = validated_url
            continue
        if key in _BATCH4_BASE_URL_DRAFT_KEYS:
            validated_url, url_err = validate_endpoint_base_url(stripped)
            if url_err is not None or validated_url is None:
                return {}, set(), ProbeResult(
                    ok=False,
                    network_reachable=False,
                    credentials_valid=None,
                    verdict="format_invalid",
                    detail_code=url_err or "invalid_base_url",
                )
            cleaned_draft[key] = validated_url
            continue
        if key == DALTON_EMBEDDING_PROVIDER_KEY:
            from src.dalton.embeddings.config import SUPPORTED_EMBEDDING_PROVIDERS

            lowered_prov = stripped.lower()
            if lowered_prov not in SUPPORTED_EMBEDDING_PROVIDERS:
                return {}, set(), ProbeResult(
                    ok=False,
                    network_reachable=False,
                    credentials_valid=None,
                    verdict="format_invalid",
                    detail_code="invalid_embedding_provider",
                )
            cleaned_draft[key] = lowered_prov
            continue
        if key == DALTON_EMBEDDING_DIMENSIONS_KEY:
            from src.dalton.embeddings.config import MAX_EMBEDDING_DIMENSIONS

            if not stripped.isdigit() or not (1 <= int(stripped) <= MAX_EMBEDDING_DIMENSIONS):
                return {}, set(), ProbeResult(
                    ok=False,
                    network_reachable=False,
                    credentials_valid=None,
                    verdict="format_invalid",
                    detail_code="invalid_number_range",
                )
            cleaned_draft[key] = str(int(stripped))
            continue
        if key == DALTON_EMBED_MAX_CONCURRENCY_KEY:
            from src.dalton.embeddings.client import MAX_DIRECT_CONCURRENCY_UPPER_BOUND

            if not stripped.isdigit() or not (
                1 <= int(stripped) <= MAX_DIRECT_CONCURRENCY_UPPER_BOUND
            ):
                return {}, set(), ProbeResult(
                    ok=False,
                    network_reachable=False,
                    credentials_valid=None,
                    verdict="format_invalid",
                    detail_code="invalid_number_range",
                )
            cleaned_draft[key] = str(int(stripped))
            continue
        if key in (DALTON_EMBEDDING_TASK_TYPE_DOC_KEY, DALTON_EMBEDDING_TASK_TYPE_QUERY_KEY):
            cleaned_tt, tt_invalid = _validate_credential_value(stripped)
            if tt_invalid or cleaned_tt is None:
                return {}, set(), ProbeResult(
                    ok=False,
                    network_reachable=False,
                    credentials_valid=None,
                    verdict="format_invalid",
                    detail_code="invalid_embedding_task_type",
                )
            cleaned_draft[key] = cleaned_tt.upper()
            continue
        if key == DALTON_DISCORD_BOT_TOKEN_KEY:
            cleaned_tok, tok_invalid = validate_discord_bot_token_value(raw)
            if tok_invalid or cleaned_tok is None:
                return {}, set(), ProbeResult(
                    ok=False,
                    network_reachable=False,
                    credentials_valid=None,
                    verdict="format_invalid",
                    detail_code="invalid_discord_bot_token",
                )
            cleaned_draft[key] = cleaned_tok
            continue
        if key == DALTON_DISCORD_APPLICATION_ID_KEY:
            cleaned_app_id, app_id_invalid = validate_discord_application_id_value(stripped)
            if app_id_invalid or cleaned_app_id is None:
                return {}, set(), ProbeResult(
                    ok=False,
                    network_reachable=False,
                    credentials_valid=None,
                    verdict="format_invalid",
                    detail_code="invalid_discord_application_id",
                )
            cleaned_draft[key] = cleaned_app_id
            continue
        cleaned, is_invalid = _validate_credential_value(stripped)
        if is_invalid or cleaned is None:
            return {}, set(), ProbeResult(
                ok=False,
                network_reachable=False,
                credentials_valid=None,
                verdict="format_invalid",
                detail_code="invalid_format",
            )
        cleaned_draft[key] = cleaned

    if unknown_errors:
        raise DeploymentSettingValidationError(unknown_errors)

    return cleaned_draft, cleared_keys, None


async def probe_google_oauth(
    client_id: str,
    client_secret: str,
    *,
    redirect_uri: str,
    http_client: httpx.AsyncClient | None = None,
) -> ProbeResult:
    """Verify Google OAuth client credentials against Google's official token endpoint."""
    form_data = {
        "client_id": client_id,
        "client_secret": client_secret,
        "code": GOOGLE_PROBE_INVALID_CODE,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    }
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            if http_client is not None:
                response = await http_client.post(
                    GOOGLE_TOKEN_ENDPOINT,
                    data=form_data,
                    headers={"Accept": "application/json"},
                )
            else:
                async with create_probe_http_client() as owned_client:
                    response = await owned_client.post(
                        GOOGLE_TOKEN_ENDPOINT,
                        data=form_data,
                        headers={"Accept": "application/json"},
                    )
    except (TimeoutError, httpx.TimeoutException) as exc:
        logger.info(
            "Deployment credential probe failed target=google_oauth error=%s",
            type(exc).__name__,
        )
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="network_error",
            detail_code="network_timeout",
        )
    except httpx.HTTPError as exc:
        logger.info(
            "Deployment credential probe failed target=google_oauth error=%s",
            type(exc).__name__,
        )
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="network_error",
            detail_code="network_error",
        )

    status_code = response.status_code
    error_code = ""
    try:
        payload = response.json()
        if isinstance(payload, Mapping):
            error_code = str(payload.get("error") or "").strip().lower()
    except ValueError:
        error_code = ""

    if status_code == 429:
        result = ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=None,
            verdict="rate_limited",
            detail_code="rate_limited",
        )
    elif status_code == 401 or error_code in ("invalid_client", "unauthorized_client"):
        detail = (
            error_code
            if error_code in ("invalid_client", "unauthorized_client")
            else "invalid_client"
        )
        result = ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=False,
            verdict="invalid_credentials",
            detail_code=detail,
        )
    elif status_code == 400 and error_code == "invalid_grant":
        result = ProbeResult(
            ok=True,
            network_reachable=True,
            credentials_valid=True,
            verdict="valid",
            detail_code="invalid_grant_verified",
        )
    elif status_code >= 500:
        result = ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=None,
            verdict="network_error",
            detail_code=f"upstream_http_{status_code}",
        )
    else:
        detail = (
            error_code
            if error_code in ("invalid_request", "unsupported_grant_type", "access_denied")
            else f"http_{status_code}"
        )
        result = ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=False,
            verdict="invalid_credentials",
            detail_code=detail,
        )

    logger.info(
        "Deployment credential probe finished target=google_oauth verdict=%s detail_code=%s",
        result.verdict,
        result.detail_code,
    )
    return result


async def probe_feishu_app(
    app_id: str,
    app_secret: str,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> ProbeResult:
    """Verify Feishu self-built app credentials against ``tenant_access_token/internal``.

    When Feishu returns ``code == 0``, the issued ``tenant_access_token`` is
    discarded immediately without caching, logging, or returning it.
    """
    body = {"app_id": app_id, "app_secret": app_secret}
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            if http_client is not None:
                response = await http_client.post(
                    FEISHU_TENANT_TOKEN_ENDPOINT,
                    json=body,
                    headers={"Accept": "application/json"},
                )
            else:
                async with create_probe_http_client() as owned_client:
                    response = await owned_client.post(
                        FEISHU_TENANT_TOKEN_ENDPOINT,
                        json=body,
                        headers={"Accept": "application/json"},
                    )
    except (TimeoutError, httpx.TimeoutException) as exc:
        logger.info(
            "Deployment credential probe failed target=feishu_app error=%s",
            type(exc).__name__,
        )
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="network_error",
            detail_code="network_timeout",
        )
    except httpx.HTTPError as exc:
        logger.info(
            "Deployment credential probe failed target=feishu_app error=%s",
            type(exc).__name__,
        )
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="network_error",
            detail_code="network_error",
        )

    status_code = response.status_code
    feishu_code: int | None = None
    try:
        payload = response.json()
        if isinstance(payload, Mapping):
            raw_code = payload.get("code")
            if isinstance(raw_code, int) and not isinstance(raw_code, bool):
                feishu_code = raw_code
        # Drop reference to the parsed payload immediately so tenant_access_token is never retained.
        payload = None
    except ValueError:
        feishu_code = None

    if status_code == 429 or feishu_code == 99991400:
        result = ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=None,
            verdict="rate_limited",
            detail_code="rate_limited",
        )
    elif status_code == 200 and feishu_code == 0:
        result = ProbeResult(
            ok=True,
            network_reachable=True,
            credentials_valid=True,
            verdict="valid",
            detail_code="feishu_token_verified",
        )
    elif feishu_code == 10003:
        result = ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=False,
            verdict="invalid_credentials",
            detail_code="feishu_invalid_param",
        )
    elif feishu_code == 10014:
        result = ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=False,
            verdict="invalid_credentials",
            detail_code="feishu_app_unavailable",
        )
    elif feishu_code in _FEISHU_SECRET_ERROR_CODES:
        result = ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=False,
            verdict="invalid_credentials",
            detail_code="feishu_invalid_secret",
        )
    elif status_code >= 500:
        result = ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=None,
            verdict="network_error",
            detail_code=f"upstream_http_{status_code}",
        )
    elif feishu_code is not None or status_code in (400, 401, 403):
        result = ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=False,
            verdict="invalid_credentials",
            detail_code="feishu_invalid_credentials",
        )
    else:
        result = ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=None,
            verdict="network_error",
            detail_code=f"http_{status_code}",
        )

    logger.info(
        "Deployment credential probe finished target=feishu_app verdict=%s detail_code=%s",
        result.verdict,
        result.detail_code,
    )
    return result


def _classify_fmp_response(response: httpx.Response) -> ProbeResult:
    status = response.status_code
    if status in (402, 429):
        return ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=None,
            verdict="rate_limited",
            detail_code="rate_limited" if status == 429 else "plan_limit",
        )
    if status in (401, 403):
        return ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=False,
            verdict="invalid_credentials",
            detail_code="fmp_invalid_key",
        )
    if status >= 500:
        return ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=None,
            verdict="network_error",
            detail_code=f"upstream_http_{status}",
        )
    if status == 200:
        try:
            payload = response.json()
        except ValueError:
            return ProbeResult(
                ok=False,
                network_reachable=True,
                credentials_valid=False,
                verdict="invalid_credentials",
                detail_code="fmp_invalid_response",
            )
        if isinstance(payload, Mapping) and "limit reach" in str(
            payload.get("Error Message") or ""
        ).lower():
            return ProbeResult(
                ok=False,
                network_reachable=True,
                credentials_valid=None,
                verdict="rate_limited",
                detail_code="fmp_limit_reached",
            )
        if isinstance(payload, list) and len(payload) > 0:
            return ProbeResult(
                ok=True,
                network_reachable=True,
                credentials_valid=True,
                verdict="valid",
                detail_code="fmp_verified",
            )
        return ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=False,
            verdict="invalid_credentials",
            detail_code="fmp_invalid_response",
        )
    return ProbeResult(
        ok=False,
        network_reachable=True,
        credentials_valid=False,
        verdict="invalid_credentials",
        detail_code=f"http_{status}",
    )


def _classify_bocha_response(response: httpx.Response) -> ProbeResult:
    status = response.status_code
    if status in (402, 429, 432, 433):
        return ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=None,
            verdict="rate_limited",
            detail_code="rate_limited",
        )
    if status in (401, 403):
        return ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=False,
            verdict="invalid_credentials",
            detail_code="bocha_invalid_credentials",
        )
    if status >= 500:
        return ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=None,
            verdict="network_error",
            detail_code=f"upstream_http_{status}",
        )
    if status < 300:
        try:
            payload = response.json()
        except ValueError:
            return ProbeResult(
                ok=False,
                network_reachable=True,
                credentials_valid=False,
                verdict="invalid_credentials",
                detail_code="bocha_invalid_response",
            )
        if isinstance(payload, Mapping):
            raw_code = payload.get("code")
            if isinstance(raw_code, int) and not isinstance(raw_code, bool):
                if raw_code == 200:
                    return ProbeResult(
                        ok=True,
                        network_reachable=True,
                        credentials_valid=True,
                        verdict="valid",
                        detail_code="bocha_verified",
                    )
                if raw_code in (402, 429, 432, 433):
                    return ProbeResult(
                        ok=False,
                        network_reachable=True,
                        credentials_valid=None,
                        verdict="rate_limited",
                        detail_code="bocha_rate_limited",
                    )
            msg = str(payload.get("msg") or payload.get("message") or "").lower()
            if "limit" in msg or "quota" in msg or "rate" in msg:
                return ProbeResult(
                    ok=False,
                    network_reachable=True,
                    credentials_valid=None,
                    verdict="rate_limited",
                    detail_code="bocha_rate_limited",
                )
        return ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=False,
            verdict="invalid_credentials",
            detail_code="bocha_invalid_credentials",
        )
    return ProbeResult(
        ok=False,
        network_reachable=True,
        credentials_valid=False,
        verdict="invalid_credentials",
        detail_code=f"http_{status}",
    )


def _classify_standard_vendor_response(response: httpx.Response) -> ProbeResult:
    status = response.status_code
    if status < 300:
        return ProbeResult(
            ok=True,
            network_reachable=True,
            credentials_valid=True,
            verdict="valid",
            detail_code="vendor_verified",
        )
    if status in (401, 403):
        return ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=False,
            verdict="invalid_credentials",
            detail_code="invalid_credentials",
        )
    if status in (402, 429, 432, 433):
        return ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=None,
            verdict="rate_limited",
            detail_code="rate_limited",
        )
    if status >= 500:
        return ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=None,
            verdict="network_error",
            detail_code=f"upstream_http_{status}",
        )
    return ProbeResult(
        ok=False,
        network_reachable=True,
        credentials_valid=False,
        verdict="invalid_credentials",
        detail_code=f"http_{status}",
    )


async def probe_vendor_key(
    target: ProbeTarget,
    api_key: str,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> ProbeResult:
    """Execute one vendor-key probe reusing ``setup_settings/key_test.py`` endpoint specs."""
    spec_key = _VENDOR_KEY_PROBE_MAP.get(target)
    spec = get_probe_spec(spec_key) if spec_key else None
    if spec is None:
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="format_invalid",
            detail_code="unsupported_probe",
        )

    auth_val = f"Bearer {api_key}" if spec.bearer else api_key
    headers = {spec.header: auth_val, "Accept": "application/json"}
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            if http_client is not None:
                response = await http_client.request(
                    spec.method,
                    spec.url,
                    params=spec.params or None,
                    json=spec.json,
                    headers=headers,
                )
            else:
                async with create_probe_http_client() as owned_client:
                    response = await owned_client.request(
                        spec.method,
                        spec.url,
                        params=spec.params or None,
                        json=spec.json,
                        headers=headers,
                    )
    except (TimeoutError, httpx.TimeoutException) as exc:
        logger.info(
            "Deployment credential probe failed target=%s error=%s",
            target,
            type(exc).__name__,
        )
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="network_error",
            detail_code="network_timeout",
        )
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        logger.info(
            "Deployment credential probe failed target=%s error=%s",
            target,
            type(exc).__name__,
        )
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="network_error",
            detail_code="network_error",
        )

    if target == "fmp":
        result = _classify_fmp_response(response)
    elif target == "bocha":
        result = _classify_bocha_response(response)
    else:
        result = _classify_standard_vendor_response(response)

    logger.info(
        "Deployment credential probe finished target=%s verdict=%s detail_code=%s",
        target,
        result.verdict,
        result.detail_code,
    )
    return result


async def probe_plugin_marketplace(
    url: str,
    token: str | None = None,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> ProbeResult:
    """Verify plugin marketplace URL (+ optional private GitHub token) via ``pin_public_url`` (§3.2).

    Logs only the parsed hostname (never full URL, query, fragment, or token).
    """
    validated_url, _err_setting, combo_err = validate_marketplace_url_and_token(url, token)
    if combo_err is not None or validated_url is None:
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="format_invalid",
            detail_code=combo_err or "invalid_marketplace_url",
        )

    host_label = marketplace_url_host(validated_url)
    try:
        archive_url, _subdir = normalize_forge_url(validated_url)
    except ValueError:
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="format_invalid",
            detail_code="invalid_marketplace_url",
        )

    cleaned_token = (token or "").strip()
    if cleaned_token:
        repo_info = forge_repository(validated_url)
        assert repo_info is not None
        repo_url, ref = repo_info
        target_url = (
            f"https://api.github.com/repos{urlsplit(repo_url).path}"
            f"/commits/{quote(ref or 'HEAD', safe='')}?per_page=1"
        )
        headers = {
            "Authorization": f"Bearer {cleaned_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
    else:
        target_url = archive_url
        headers = {"Accept": "*/*"}

    try:
        pinned = await pin_public_url(target_url)
    except (EgressBlockedError, OAuthHopBlocked) as exc:
        logger.info(
            "Deployment credential probe blocked target=plugin_marketplace host=%s error=%s",
            host_label,
            type(exc).__name__,
        )
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="format_invalid",
            detail_code="egress_blocked",
        )

    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            if http_client is not None:
                async with http_client.stream("GET", target_url, headers=headers) as response:
                    status = response.status_code
            else:
                async with pinned_stream_client(
                    pinned,
                    max_bytes=_MARKETPLACE_PROBE_MAX_BYTES,
                ) as owned_client:
                    async with owned_client.stream("GET", target_url, headers=headers) as response:
                        status = response.status_code
    except (TimeoutError, httpx.TimeoutException, httpx2.TimeoutException) as exc:
        logger.info(
            "Deployment credential probe failed target=plugin_marketplace host=%s error=%s",
            host_label,
            type(exc).__name__,
        )
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="network_error",
            detail_code="network_timeout",
        )
    except (httpx.HTTPError, httpx2.HTTPError, OAuthHopBlocked, OSError) as exc:
        logger.info(
            "Deployment credential probe failed target=plugin_marketplace host=%s error=%s",
            host_label,
            type(exc).__name__,
        )
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="network_error",
            detail_code="network_error",
        )

    success_statuses = (200,) if cleaned_token else (200, 302)
    if status in success_statuses:
        result = ProbeResult(
            ok=True,
            network_reachable=True,
            credentials_valid=True,
            verdict="valid",
            detail_code="marketplace_verified",
        )
    elif status in (401, 403, 404):
        result = ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=False,
            verdict="invalid_credentials",
            detail_code="marketplace_access_denied",
        )
    elif status == 429:
        result = ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=None,
            verdict="rate_limited",
            detail_code="rate_limited",
        )
    elif status >= 500:
        result = ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=None,
            verdict="network_error",
            detail_code=f"upstream_http_{status}",
        )
    else:
        result = ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=False,
            verdict="invalid_credentials",
            detail_code=f"http_{status}",
        )

    logger.info(
        "Deployment credential probe finished target=plugin_marketplace host=%s verdict=%s detail_code=%s",
        host_label,
        result.verdict,
        result.detail_code,
    )
    return result


async def probe_discord_bot(
    bot_token: str,
    application_id: str | None = None,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> ProbeResult:
    """Verify Discord bot token (and optional Application ID) via ``/oauth2/applications/@me`` (§3.2)."""
    cleaned_tok, tok_invalid = validate_discord_bot_token_value(bot_token)
    if tok_invalid or not cleaned_tok:
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="format_invalid",
            detail_code="invalid_discord_bot_token",
        )
    cleaned_app_id: str | None = None
    if application_id is not None and application_id.strip():
        cleaned_app_id, app_id_invalid = validate_discord_application_id_value(application_id)
        if app_id_invalid or not cleaned_app_id:
            return ProbeResult(
                ok=False,
                network_reachable=False,
                credentials_valid=None,
                verdict="format_invalid",
                detail_code="invalid_discord_application_id",
            )

    headers = {
        "Authorization": f"Bot {cleaned_tok}",
        "Accept": "application/json",
    }
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            if http_client is not None:
                response = await http_client.get(
                    DISCORD_OAUTH_APPLICATION_ME_ENDPOINT,
                    headers=headers,
                )
            else:
                async with create_probe_http_client() as owned_client:
                    response = await owned_client.get(
                        DISCORD_OAUTH_APPLICATION_ME_ENDPOINT,
                        headers=headers,
                    )
    except (TimeoutError, httpx.TimeoutException) as exc:
        logger.info(
            "Deployment credential probe failed target=discord_bot error=%s",
            type(exc).__name__,
        )
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="network_error",
            detail_code="network_timeout",
        )
    except httpx.HTTPError as exc:
        logger.info(
            "Deployment credential probe failed target=discord_bot error=%s",
            type(exc).__name__,
        )
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="network_error",
            detail_code="network_error",
        )

    status_code = response.status_code
    if status_code == 429:
        result = ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=None,
            verdict="rate_limited",
            detail_code="rate_limited",
        )
    elif status_code in (401, 403):
        result = ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=False,
            verdict="invalid_credentials",
            detail_code="discord_invalid_token",
        )
    elif status_code >= 500:
        result = ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=None,
            verdict="network_error",
            detail_code=f"upstream_http_{status_code}",
        )
    elif status_code == 200:
        remote_id = ""
        try:
            payload = response.json()
            if isinstance(payload, Mapping):
                raw_id = payload.get("id")
                if raw_id is not None:
                    remote_id = str(raw_id).strip()
            payload = None
        except ValueError:
            remote_id = ""

        if not remote_id:
            result = ProbeResult(
                ok=False,
                network_reachable=True,
                credentials_valid=False,
                verdict="invalid_credentials",
                detail_code="discord_invalid_response",
            )
        elif cleaned_app_id is not None and remote_id != cleaned_app_id:
            result = ProbeResult(
                ok=False,
                network_reachable=True,
                credentials_valid=False,
                verdict="invalid_credentials",
                detail_code="discord_app_id_mismatch",
            )
        else:
            result = ProbeResult(
                ok=True,
                network_reachable=True,
                credentials_valid=True,
                verdict="valid",
                detail_code="discord_verified",
            )
    else:
        result = ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=False,
            verdict="invalid_credentials",
            detail_code=f"http_{status_code}",
        )

    logger.info(
        "Deployment credential probe finished target=discord_bot verdict=%s detail_code=%s",
        result.verdict,
        result.detail_code,
    )
    return result


async def _run_discord_bot_probe(
    cleaned_draft: Mapping[str, str],
    cleared_keys: set[str],
    *,
    expected_revision: int | None,
    http_client: httpx.AsyncClient | None,
) -> ProbeResult:
    if DALTON_DISCORD_BOT_TOKEN_KEY in cleared_keys:
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="format_invalid",
            detail_code="incomplete_credential_group",
        )

    all_draft_supplied = DALTON_DISCORD_BOT_TOKEN_KEY in cleaned_draft and (
        DALTON_DISCORD_APPLICATION_ID_KEY in cleaned_draft
        or DALTON_DISCORD_APPLICATION_ID_KEY in cleared_keys
    )
    if all_draft_supplied:
        existing: dict[str, str] = {}
    else:
        existing = await _resolve_existing_group_values(
            "discord_bot",
            expected_revision=expected_revision,
            require_revision_on_saved=True,
        )

    eff_token = cleaned_draft.get(
        DALTON_DISCORD_BOT_TOKEN_KEY,
        existing.get(DALTON_DISCORD_BOT_TOKEN_KEY, ""),
    )
    if DALTON_DISCORD_APPLICATION_ID_KEY in cleared_keys:
        eff_app_id = ""
    elif DALTON_DISCORD_APPLICATION_ID_KEY in cleaned_draft:
        eff_app_id = cleaned_draft[DALTON_DISCORD_APPLICATION_ID_KEY]
    else:
        eff_app_id = existing.get(DALTON_DISCORD_APPLICATION_ID_KEY, "")

    if not eff_token:
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="format_invalid",
            detail_code="incomplete_credential_group",
        )
    return await probe_discord_bot(
        eff_token,
        eff_app_id or None,
        http_client=http_client,
    )


async def _run_firecrawl_probe(
    cleaned_draft: Mapping[str, str],
    cleared_keys: set[str],
    *,
    slot: int | None,
    expected_revision: int | None,
    http_client: httpx.AsyncClient | None,
) -> ProbeResult:
    if FIRECRAWL_API_KEY in cleared_keys:
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="format_invalid",
            detail_code="incomplete_credential_group",
        )
    if FIRECRAWL_API_KEY in cleaned_draft:
        return await probe_vendor_key(
            "firecrawl_keys",
            cleaned_draft[FIRECRAWL_API_KEY],
            http_client=http_client,
        )

    eff_slot = 1 if slot is None else slot
    if not isinstance(eff_slot, int) or isinstance(eff_slot, bool) or eff_slot < 1:
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="format_invalid",
            detail_code="invalid_slot_reference",
        )

    env_pool = resolve_firecrawl_key_pool(saved_rows_override={})
    if env_pool.source == "env":
        if eff_slot > len(env_pool.keys):
            return ProbeResult(
                ok=False,
                network_reachable=False,
                credentials_valid=None,
                verdict="format_invalid",
                detail_code="invalid_slot_reference",
            )
        return await probe_vendor_key(
            "firecrawl_keys",
            env_pool.keys[eff_slot - 1],
            http_client=http_client,
        )

    current_revision, saved_rows = await read_settings_snapshot()
    if expected_revision is not None and expected_revision != current_revision:
        raise DeploymentSettingConflictError(
            "revision_conflict", current_revision=current_revision
        )
    saved_pool = resolve_firecrawl_key_pool(
        environ_override={},
        saved_rows_override=saved_rows,
        revision_override=current_revision,
    )
    if saved_pool.source == "saved":
        if expected_revision is None:
            raise DeploymentSettingConflictError(
                "revision_conflict", current_revision=current_revision
            )
        if eff_slot > len(saved_pool.keys):
            return ProbeResult(
                ok=False,
                network_reachable=False,
                credentials_valid=None,
                verdict="format_invalid",
                detail_code="invalid_slot_reference",
            )
        return await probe_vendor_key(
            "firecrawl_keys",
            saved_pool.keys[eff_slot - 1],
            http_client=http_client,
        )

    return ProbeResult(
        ok=False,
        network_reachable=False,
        credentials_valid=None,
        verdict="format_invalid",
        detail_code="incomplete_credential_group",
    )


async def _run_marketplace_probe(
    cleaned_draft: Mapping[str, str],
    cleared_keys: set[str],
    *,
    expected_revision: int | None,
    confirm_url_rebind: bool,
    http_client: httpx.AsyncClient | None,
) -> ProbeResult:
    if PLUGIN_MARKETPLACE_URL_KEY in cleared_keys:
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="format_invalid",
            detail_code="incomplete_credential_group",
        )

    all_draft_supplied = (
        PLUGIN_MARKETPLACE_URL_KEY in cleaned_draft
        and (
            PLUGIN_MARKETPLACE_TOKEN_KEY in cleaned_draft
            or PLUGIN_MARKETPLACE_TOKEN_KEY in cleared_keys
        )
    )
    # Always inspect current effective/saved marketplace config so complete-draft URL
    # rebinds still enforce the same ``confirm_url_rebind`` check as ``PUT`` when a
    # private token is already stored.
    existing = await _resolve_existing_group_values(
        "plugin_marketplace",
        expected_revision=expected_revision,
        require_revision_on_saved=not all_draft_supplied,
    )
    old_url = existing.get(PLUGIN_MARKETPLACE_URL_KEY, "")
    old_token = existing.get(PLUGIN_MARKETPLACE_TOKEN_KEY, "")
    draft_url = cleaned_draft.get(PLUGIN_MARKETPLACE_URL_KEY)
    url_changed = draft_url is not None and draft_url != old_url
    if url_changed and old_token:
        token_addressed = (
            PLUGIN_MARKETPLACE_TOKEN_KEY in cleaned_draft
            or PLUGIN_MARKETPLACE_TOKEN_KEY in cleared_keys
        )
        if not token_addressed or not confirm_url_rebind:
            return ProbeResult(
                ok=False,
                network_reachable=False,
                credentials_valid=None,
                verdict="format_invalid",
                detail_code="token_reentry_required_on_url_change",
            )
    eff_url = draft_url if draft_url is not None else old_url
    if PLUGIN_MARKETPLACE_TOKEN_KEY in cleared_keys:
        eff_token = ""
    elif PLUGIN_MARKETPLACE_TOKEN_KEY in cleaned_draft:
        eff_token = cleaned_draft[PLUGIN_MARKETPLACE_TOKEN_KEY]
    else:
        eff_token = old_token

    if not eff_url:
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="format_invalid",
            detail_code="incomplete_credential_group",
        )
    return await probe_plugin_marketplace(
        eff_url,
        eff_token or None,
        http_client=http_client,
    )


def _response_mentions_bad_api_key(response: httpx.Response) -> bool:
    """Bounded inspection for 400 responses that indicate an invalid API key (e.g. xAI / Gemini)."""
    try:
        snippet = (response.text or "")[:4096].lower()
    except Exception:
        return False
    return any(
        marker in snippet
        for marker in ("api key", "api_key", "invalid_api_key", "authentication")
    )


def _classify_http_probe_response(
    response: httpx.Response,
    *,
    verified_code: str,
    invalid_code: str,
    treat_400_key_error_as_invalid: bool = False,
) -> ProbeResult:
    status = response.status_code
    if status < 300:
        return ProbeResult(
            ok=True,
            network_reachable=True,
            credentials_valid=True,
            verdict="valid",
            detail_code=verified_code,
        )
    if status in (401, 403):
        return ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=False,
            verdict="invalid_credentials",
            detail_code=invalid_code,
        )
    if status == 400 and treat_400_key_error_as_invalid and _response_mentions_bad_api_key(response):
        return ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=False,
            verdict="invalid_credentials",
            detail_code=invalid_code,
        )
    if status in (402, 429):
        return ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=None,
            verdict="rate_limited",
            detail_code="rate_limited",
        )
    if status >= 500:
        return ProbeResult(
            ok=False,
            network_reachable=True,
            credentials_valid=None,
            verdict="network_error",
            detail_code=f"upstream_http_{status}",
        )
    return ProbeResult(
        ok=False,
        network_reachable=True,
        credentials_valid=False,
        verdict="invalid_credentials",
        detail_code=f"http_{status}",
    )


async def probe_llm_provider(
    target: ProbeTarget,
    api_key: str,
    *,
    base_url: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> ProbeResult:
    """Run one lightweight official model-list (or OpenRouter ``/key``) probe for an LLM API key (§3.2).

    Never logs or echoes the API key, response body, or full custom URL.
    """
    entry = _LLM_PROBE_PROVIDER_MAP.get(target)
    if entry is None:
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="format_invalid",
            detail_code="unsupported_probe",
        )
    provider_slug, _key_env, _base_env = entry

    cleaned_key, key_invalid = _validate_credential_value(api_key)
    if key_invalid or not cleaned_key:
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="format_invalid",
            detail_code="invalid_format",
        )

    validated_base: str | None = None
    if base_url is not None and str(base_url).strip():
        validated_base, url_err = validate_endpoint_base_url(str(base_url))
        if url_err is not None or validated_base is None:
            return ProbeResult(
                ok=False,
                network_reachable=False,
                credentials_valid=None,
                verdict="format_invalid",
                detail_code=url_err or "invalid_base_url",
            )

    from src.llms.llm import LLM
    from src.server.services.llm.provider_models.wire import build_list_request

    mc = LLM.get_model_config()
    info = dict((mc.flat_providers or {}).get(provider_slug) or {})
    if provider_slug == "openrouter":
        or_base = (validated_base or info.get("base_url") or "https://openrouter.ai/api/v1").rstrip("/")
        req_url = f"{or_base}/key"
        headers: dict[str, str] = {
            "Authorization": f"Bearer {cleaned_key}",
            "Accept": "application/json",
        }
    else:
        list_req = build_list_request(info, api_key=cleaned_key, base_url=validated_base)
        req_url = list_req.url
        headers = {**list_req.headers, "Accept": "application/json"}

    if validated_base is not None:
        from src.dalton.llm.egress_policy import (
            check_core_endpoint_refusal,
            is_core_llm_egress_enforced,
        )

        if is_core_llm_egress_enforced():
            refusal, _addr_cls = await check_core_endpoint_refusal(
                req_url,
                require_resolution=http_client is None,
            )
            if refusal is not None:
                logger.info(
                    "Deployment credential probe blocked target=%s host=%s",
                    target,
                    marketplace_url_host(req_url),
                )
                return ProbeResult(
                    ok=False,
                    network_reachable=False,
                    credentials_valid=None,
                    verdict="format_invalid",
                    detail_code="egress_blocked",
                )

    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            if http_client is not None:
                response = await http_client.get(req_url, headers=headers)
            else:
                async with create_probe_http_client() as owned_client:
                    response = await owned_client.get(req_url, headers=headers)
    except (TimeoutError, httpx.TimeoutException) as exc:
        logger.info(
            "Deployment credential probe failed target=%s error=%s",
            target,
            type(exc).__name__,
        )
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="network_error",
            detail_code="network_timeout",
        )
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        logger.info(
            "Deployment credential probe failed target=%s error=%s",
            target,
            type(exc).__name__,
        )
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="network_error",
            detail_code="network_error",
        )

    result = _classify_http_probe_response(
        response,
        verified_code="llm_verified",
        invalid_code="llm_invalid_credentials",
        treat_400_key_error_as_invalid=True,
    )
    logger.info(
        "Deployment credential probe finished target=%s verdict=%s detail_code=%s",
        target,
        result.verdict,
        result.detail_code,
    )
    return result


async def _run_llm_provider_probe(
    target: ProbeTarget,
    cleaned_draft: Mapping[str, str],
    cleared_keys: set[str],
    *,
    expected_revision: int | None,
    http_client: httpx.AsyncClient | None,
) -> ProbeResult:
    _provider_slug, key_env, base_env = _LLM_PROBE_PROVIDER_MAP[target]
    if key_env in cleared_keys:
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="format_invalid",
            detail_code="incomplete_credential_group",
        )

    all_draft_supplied = key_env in cleaned_draft and (
        base_env is None or base_env in cleaned_draft or base_env in cleared_keys
    )
    if all_draft_supplied:
        existing: dict[str, str] = {}
    else:
        existing = await _resolve_existing_group_values(
            target,
            expected_revision=expected_revision,
            require_revision_on_saved=True,
        )

    eff_key = cleaned_draft.get(key_env, existing.get(key_env, ""))
    if not eff_key:
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="format_invalid",
            detail_code="incomplete_credential_group",
        )

    eff_base: str | None = None
    if base_env is not None:
        if base_env in cleared_keys:
            eff_base = None
        elif base_env in cleaned_draft:
            eff_base = cleaned_draft[base_env]
        else:
            eff_base = existing.get(base_env) or None

    return await probe_llm_provider(
        target,
        eff_key,
        base_url=eff_base,
        http_client=http_client,
    )


async def probe_embedding(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> ProbeResult:
    """Run one lightweight single-text embedding probe via ``resolve_embedding_config()`` (§3.2).

    Sends keys in HTTP headers only, uses ``follow_redirects=False``, and never logs keys.
    """
    from src.dalton.embeddings.config import (
        DEFAULT_OPENAI_BASE_URL,
        EmbeddingConfigError,
        resolve_embedding_api_key,
        resolve_embedding_config,
    )

    active_profile = resolve_profile() if profile is None else profile
    try:
        cfg = resolve_embedding_config(profile=active_profile, environ=environ)
    except EmbeddingConfigError:
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="format_invalid",
            detail_code="invalid_embedding_config",
        )

    api_key = resolve_embedding_api_key(cfg.provider, environ=environ)
    cleaned_key, key_invalid = _validate_credential_value(api_key)
    if key_invalid:
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="format_invalid",
            detail_code="invalid_format",
        )
    if not cleaned_key:
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="format_invalid",
            detail_code="incomplete_credential_group",
        )

    if cfg.provider == "openai":
        raw_base = (cfg.base_url or DEFAULT_OPENAI_BASE_URL).strip()
        validated_base, url_err = validate_endpoint_base_url(raw_base)
        if url_err is not None or validated_base is None:
            return ProbeResult(
                ok=False,
                network_reachable=False,
                credentials_valid=None,
                verdict="format_invalid",
                detail_code=url_err or "invalid_base_url",
            )
        endpoint = f"{validated_base}/embeddings"
        from src.dalton.llm.egress_policy import (
            check_core_endpoint_refusal,
            is_core_llm_egress_enforced,
        )

        if is_core_llm_egress_enforced():
            refusal, _addr_cls = await check_core_endpoint_refusal(
                endpoint,
                require_resolution=http_client is None,
            )
            if refusal is not None:
                logger.info(
                    "Deployment credential probe blocked target=embedding host=%s",
                    marketplace_url_host(endpoint),
                )
                return ProbeResult(
                    ok=False,
                    network_reachable=False,
                    credentials_valid=None,
                    verdict="format_invalid",
                    detail_code="egress_blocked",
                )
        payload: dict[str, Any] = {"model": cfg.api_model_name, "input": ["ping"]}
        if cfg.api_model_name.startswith("text-embedding-3"):
            payload["dimensions"] = int(cfg.dimensions)
        headers = {
            "Authorization": f"Bearer {cleaned_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
    elif cfg.provider == "gemini":
        model_slug = quote(cfg.api_model_name, safe="")
        endpoint = f"{GEMINI_EMBED_API_BASE}/v1beta/models/{model_slug}:embedContent"
        payload = {
            "content": {"parts": [{"text": "ping"}]},
            "taskType": cfg.task_type_query,
        }
        if cfg.dimensions != 3072:
            payload["outputDimensionality"] = int(cfg.dimensions)
        headers = {
            "x-goog-api-key": cleaned_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
    else:
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="format_invalid",
            detail_code="invalid_embedding_provider",
        )

    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            if http_client is not None:
                response = await http_client.post(endpoint, json=payload, headers=headers)
            else:
                async with create_probe_http_client() as owned_client:
                    response = await owned_client.post(endpoint, json=payload, headers=headers)
    except (TimeoutError, httpx.TimeoutException) as exc:
        logger.info(
            "Deployment credential probe failed target=embedding error=%s",
            type(exc).__name__,
        )
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="network_error",
            detail_code="network_timeout",
        )
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        logger.info(
            "Deployment credential probe failed target=embedding error=%s",
            type(exc).__name__,
        )
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="network_error",
            detail_code="network_error",
        )

    if response.status_code < 300:
        vec: list[Any] | None = None
        try:
            parsed = response.json()
            if isinstance(parsed, Mapping):
                if cfg.provider == "openai":
                    data = parsed.get("data")
                    if isinstance(data, list) and data and isinstance(data[0], Mapping):
                        raw_vec = data[0].get("embedding")
                        if isinstance(raw_vec, list):
                            vec = raw_vec
                else:
                    emb = parsed.get("embedding")
                    if isinstance(emb, Mapping) and isinstance(emb.get("values"), list):
                        vec = emb["values"]
        except ValueError:
            vec = None

        if vec is None:
            result = ProbeResult(
                ok=False,
                network_reachable=True,
                credentials_valid=False,
                verdict="invalid_credentials",
                detail_code="embedding_invalid_response",
            )
        elif len(vec) != cfg.dimensions:
            result = ProbeResult(
                ok=False,
                network_reachable=True,
                credentials_valid=True,
                verdict="format_invalid",
                detail_code="embedding_dimension_mismatch",
            )
        else:
            result = ProbeResult(
                ok=True,
                network_reachable=True,
                credentials_valid=True,
                verdict="valid",
                detail_code="embedding_verified",
            )
    else:
        result = _classify_http_probe_response(
            response,
            verified_code="embedding_verified",
            invalid_code="embedding_invalid_credentials",
            treat_400_key_error_as_invalid=True,
        )

    logger.info(
        "Deployment credential probe finished target=embedding verdict=%s detail_code=%s",
        result.verdict,
        result.detail_code,
    )
    return result


async def _collect_single_snapshot_env(
    groups: tuple[str, ...],
    cleaned_draft: Mapping[str, str],
    cleared_keys: set[str],
    *,
    expected_revision: int | None,
) -> dict[str, str]:
    """Build a single-revision effective env dict across ``groups`` (``env > saved > unset``)."""
    at_start = setup_env._snapshot()
    current_revision, saved_rows = await read_settings_snapshot()
    if expected_revision is not None and expected_revision != current_revision:
        raise DeploymentSettingConflictError(
            "revision_conflict", current_revision=current_revision
        )

    eff_env: dict[str, str] = {}
    used_saved = False
    for grp in groups:
        grp_keys = group_keys(grp)
        grp_locks = group_lock_keys(grp)
        if any(setup_env.set_outside_app(k) for k in grp_locks):
            for k in grp_keys:
                raw = at_start.get(k)
                if isinstance(raw, str) and raw.strip():
                    eff_env[k] = raw.strip()
            if grp == "openai_llm":
                api_base = str(at_start.get(OPENAI_API_BASE_KEY) or "").strip()
                if api_base:
                    eff_env[OPENAI_BASE_URL_KEY] = api_base
            elif grp == "gemini_llm" and GEMINI_API_KEY not in eff_env:
                gkey = str(at_start.get(GOOGLE_API_KEY) or "").strip()
                if gkey:
                    eff_env[GEMINI_API_KEY] = gkey
        elif any(k in saved_rows for k in grp_keys):
            for k in grp_keys:
                if k in saved_rows:
                    eff_env[k] = saved_rows[k]
                    if k not in cleaned_draft and k not in cleared_keys:
                        used_saved = True

    if used_saved and expected_revision is None:
        raise DeploymentSettingConflictError(
            "revision_conflict", current_revision=current_revision
        )

    for k in cleared_keys:
        eff_env.pop(k, None)
    eff_env.update(cleaned_draft)
    return eff_env


async def _run_embedding_probe(
    cleaned_draft: Mapping[str, str],
    cleared_keys: set[str],
    *,
    profile: DeploymentProfile,
    expected_revision: int | None,
    http_client: httpx.AsyncClient | None,
) -> ProbeResult:
    groups: list[str] = ["embedding"]
    if (
        DALTON_EMBEDDING_API_KEY not in cleaned_draft
        or DALTON_EMBEDDING_BASE_URL_KEY not in cleaned_draft
    ):
        groups.append("openai_llm")
    if DALTON_EMBEDDING_API_KEY not in cleaned_draft:
        groups.append("gemini_llm")
    eff_env = await _collect_single_snapshot_env(
        tuple(groups),
        cleaned_draft,
        cleared_keys,
        expected_revision=expected_revision,
    )
    return await probe_embedding(
        profile=profile,
        environ=eff_env,
        http_client=http_client,
    )


async def probe_whisper_asr(
    *,
    api_base_url: str | None = None,
    api_key: str | None = None,
    allow_no_auth: bool = False,
    openai_api_key: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> ProbeResult:
    """Run one lightweight ``GET {base}/models`` probe for Core Whisper ASR (§3.2, §5.4.1, §7 #4).

    - When ``allow_no_auth`` is True: requires explicit ``api_base_url`` and omits ``Authorization``.
    - Falls back to ``openai_api_key`` ONLY when effective host is official ``https://api.openai.com``.
    - Validates custom endpoints with ``egress_policy`` and never logs keys or full URLs.
    """
    from src.dalton.transcription_service.whisper_worker import DEFAULT_WHISPER_API_BASE_URL

    raw_base = str(api_base_url or "").strip()
    if allow_no_auth:
        if not raw_base:
            return ProbeResult(
                ok=False,
                network_reachable=False,
                credentials_valid=None,
                verdict="format_invalid",
                detail_code="whisper_base_url_required_for_no_auth",
            )
        eff_base_raw = raw_base
        eff_key = ""
    else:
        eff_base_raw = raw_base or DEFAULT_WHISPER_API_BASE_URL
        cleaned_explicit, explicit_invalid = _validate_credential_value(api_key)
        if explicit_invalid:
            return ProbeResult(
                ok=False,
                network_reachable=False,
                credentials_valid=None,
                verdict="format_invalid",
                detail_code="invalid_format",
            )
        if is_official_openai_whisper_base_url(eff_base_raw):
            cleaned_fallback, _ = _validate_credential_value(openai_api_key)
            eff_key = cleaned_explicit or cleaned_fallback or ""
            if not eff_key:
                return ProbeResult(
                    ok=False,
                    network_reachable=False,
                    credentials_valid=None,
                    verdict="format_invalid",
                    detail_code="incomplete_credential_group",
                )
        else:
            eff_key = cleaned_explicit or ""
            if not eff_key:
                return ProbeResult(
                    ok=False,
                    network_reachable=False,
                    credentials_valid=None,
                    verdict="format_invalid",
                    detail_code="whisper_api_key_required_for_custom_endpoint",
                )

    validated_base, url_err = validate_endpoint_base_url(eff_base_raw)
    if url_err is not None or validated_base is None:
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="format_invalid",
            detail_code=url_err or "invalid_base_url",
        )

    endpoint = f"{validated_base}/models"
    host_label = marketplace_url_host(endpoint)

    from src.dalton.llm.egress_policy import (
        check_core_endpoint_refusal,
        is_core_llm_egress_enforced,
    )

    if is_core_llm_egress_enforced():
        refusal, _addr_cls = await check_core_endpoint_refusal(
            endpoint,
            require_resolution=http_client is None,
        )
        if refusal is not None:
            logger.info(
                "Deployment credential probe blocked target=whisper_asr host=%s",
                host_label,
            )
            return ProbeResult(
                ok=False,
                network_reachable=False,
                credentials_valid=None,
                verdict="format_invalid",
                detail_code="egress_blocked",
            )

    headers: dict[str, str] = {"Accept": "application/json"}
    if not allow_no_auth and eff_key:
        headers["Authorization"] = f"Bearer {eff_key}"

    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            if http_client is not None:
                response = await http_client.get(endpoint, headers=headers)
            else:
                async with create_probe_http_client() as owned_client:
                    response = await owned_client.get(endpoint, headers=headers)
    except (TimeoutError, httpx.TimeoutException) as exc:
        logger.info(
            "Deployment credential probe failed target=whisper_asr host=%s error=%s",
            host_label,
            type(exc).__name__,
        )
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="network_error",
            detail_code="network_timeout",
        )
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        logger.info(
            "Deployment credential probe failed target=whisper_asr host=%s error=%s",
            host_label,
            type(exc).__name__,
        )
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="network_error",
            detail_code="network_error",
        )

    result = _classify_http_probe_response(
        response,
        verified_code="whisper_verified",
        invalid_code="whisper_invalid_credentials",
    )
    logger.info(
        "Deployment credential probe finished target=whisper_asr host=%s verdict=%s detail_code=%s",
        host_label,
        result.verdict,
        result.detail_code,
    )
    return result


async def _run_whisper_asr_probe(
    cleaned_draft: Mapping[str, str],
    cleared_keys: set[str],
    *,
    expected_revision: int | None,
    http_client: httpx.AsyncClient | None,
) -> ProbeResult:
    # Fast path when the draft explicitly specifies allow_no_auth=true + base_url (zero DB reads needed).
    if (
        cleaned_draft.get(DALTON_WHISPER_ALLOW_NO_AUTH_KEY) == "true"
        and DALTON_WHISPER_API_BASE_URL_KEY in cleaned_draft
    ):
        return await probe_whisper_asr(
            api_base_url=cleaned_draft[DALTON_WHISPER_API_BASE_URL_KEY],
            api_key=None,
            allow_no_auth=True,
            openai_api_key=None,
            http_client=http_client,
        )

    groups: tuple[str, ...] = (
        ("whisper_asr",)
        if DALTON_WHISPER_API_KEY in cleaned_draft
        else ("whisper_asr", "openai_llm")
    )
    eff_env = await _collect_single_snapshot_env(
        groups,
        cleaned_draft,
        cleared_keys,
        expected_revision=expected_revision,
    )
    eff_base = eff_env.get(DALTON_WHISPER_API_BASE_URL_KEY, "")
    eff_key = eff_env.get(DALTON_WHISPER_API_KEY, "")
    eff_no_auth = eff_env.get(DALTON_WHISPER_ALLOW_NO_AUTH_KEY, "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    eff_openai_key = eff_env.get(OPENAI_API_KEY, "")
    return await probe_whisper_asr(
        api_base_url=eff_base or None,
        api_key=eff_key or None,
        allow_no_auth=eff_no_auth,
        openai_api_key=eff_openai_key or None,
        http_client=http_client,
    )


async def run_credential_probe(
    target: ProbeTarget,
    draft_values: Mapping[str, Any] | None = None,
    *,
    profile: DeploymentProfile | None = None,
    expected_revision: int | None = None,
    slot: int | None = None,
    confirm_url_rebind: bool = False,
    http_client: httpx.AsyncClient | None = None,
) -> ProbeResult:
    """Resolve effective or draft credentials for ``target`` and run its real-endpoint probe.

    Enforces ``DEFAULT_MAX_BATCH`` and ``profile`` visibility gates, saved-secret
    ``expected_revision`` fencing, and a single end-to-end deadline
    (``PROBE_TOTAL_TIMEOUT_SECONDS``).
    """
    active_profile = resolve_profile() if profile is None else profile
    _assert_probe_target_allowed(target, active_profile)

    cleaned_draft, cleared_keys, format_error = _validate_draft_values(
        target, draft_values or {}
    )
    if format_error is not None:
        return format_error

    group_spec = get_credential_group_spec(target)
    assert group_spec is not None
    require_rev = group_spec.batch >= 2

    try:
        async with asyncio.timeout(PROBE_TOTAL_TIMEOUT_SECONDS):
            if target == "firecrawl_keys":
                return await _run_firecrawl_probe(
                    cleaned_draft,
                    cleared_keys,
                    slot=slot,
                    expected_revision=expected_revision,
                    http_client=http_client,
                )

            if target == "plugin_marketplace":
                return await _run_marketplace_probe(
                    cleaned_draft,
                    cleared_keys,
                    expected_revision=expected_revision,
                    confirm_url_rebind=confirm_url_rebind,
                    http_client=http_client,
                )

            if target == "discord_bot":
                return await _run_discord_bot_probe(
                    cleaned_draft,
                    cleared_keys,
                    expected_revision=expected_revision,
                    http_client=http_client,
                )

            if target in _LLM_PROBE_PROVIDER_MAP:
                return await _run_llm_provider_probe(
                    target,
                    cleaned_draft,
                    cleared_keys,
                    expected_revision=expected_revision,
                    http_client=http_client,
                )

            if target == "embedding":
                return await _run_embedding_probe(
                    cleaned_draft,
                    cleared_keys,
                    profile=active_profile,
                    expected_revision=expected_revision,
                    http_client=http_client,
                )

            if target == "whisper_asr":
                return await _run_whisper_asr_probe(
                    cleaned_draft,
                    cleared_keys,
                    expected_revision=expected_revision,
                    http_client=http_client,
                )

            keys = group_keys(target)
            if cleared_keys:
                return ProbeResult(
                    ok=False,
                    network_reachable=False,
                    credentials_valid=None,
                    verdict="format_invalid",
                    detail_code="incomplete_credential_group",
                )

            if all(k in cleaned_draft for k in keys):
                effective = dict(cleaned_draft)
            else:
                existing = await _resolve_existing_group_values(
                    target,
                    expected_revision=expected_revision,
                    require_revision_on_saved=require_rev,
                )
                effective = dict(existing)
                effective.update(cleaned_draft)

            resolved: dict[str, str] = {}
            for key in keys:
                cleaned, is_invalid = _validate_credential_value(effective.get(key))
                if is_invalid:
                    return ProbeResult(
                        ok=False,
                        network_reachable=False,
                        credentials_valid=None,
                        verdict="format_invalid",
                        detail_code="invalid_format",
                    )
                if cleaned is None:
                    return ProbeResult(
                        ok=False,
                        network_reachable=False,
                        credentials_valid=None,
                        verdict="format_invalid",
                        detail_code="incomplete_credential_group",
                    )
                resolved[key] = cleaned

            if target == "google_oauth":
                redirect_uri = (
                    build_integration_redirect_uri("google")
                    or f"http://localhost{GOOGLE_OAUTH_CALLBACK_PATH}"
                )
                return await probe_google_oauth(
                    resolved[GOOGLE_OAUTH_CLIENT_ID_KEY],
                    resolved[GOOGLE_OAUTH_CLIENT_SECRET_KEY],
                    redirect_uri=redirect_uri,
                    http_client=http_client,
                )

            if target == "feishu_app":
                return await probe_feishu_app(
                    resolved[FEISHU_APP_ID_KEY],
                    resolved[FEISHU_APP_SECRET_KEY],
                    http_client=http_client,
                )

            return await probe_vendor_key(
                target,
                resolved[keys[0]],
                http_client=http_client,
            )
    except DeploymentSettingConflictError:
        raise
    except TimeoutError as exc:
        logger.info(
            "Deployment credential probe timed out target=%s error=%s",
            target,
            type(exc).__name__,
        )
        return ProbeResult(
            ok=False,
            network_reachable=False,
            credentials_valid=None,
            verdict="network_error",
            detail_code="probe_timeout",
        )


__all__ = [
    "DISCORD_OAUTH_APPLICATION_ME_ENDPOINT",
    "FEISHU_TENANT_TOKEN_ENDPOINT",
    "GEMINI_EMBED_API_BASE",
    "GOOGLE_PROBE_INVALID_CODE",
    "GOOGLE_TOKEN_ENDPOINT",
    "PROBE_TIMEOUT_SECONDS",
    "PROBE_TOTAL_TIMEOUT_SECONDS",
    "ProbeResult",
    "ProbeTarget",
    "ProbeVerdict",
    "create_probe_http_client",
    "probe_discord_bot",
    "probe_embedding",
    "probe_feishu_app",
    "probe_google_oauth",
    "probe_llm_provider",
    "probe_plugin_marketplace",
    "probe_vendor_key",
    "probe_whisper_asr",
    "run_credential_probe",
]
