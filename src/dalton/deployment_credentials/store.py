"""Single-snapshot REPEATABLE READ storage and transactional group writes (§2.3, §3.3).

All writes to ``deployment_settings`` in Dalton go through ``write_settings()``,
which runs on one database connection and one transaction under a transactional
advisory lock, verifies ``expected_revision`` via ``FOR UPDATE``, validates
allowlist / env locks / Batch 1 Feishu Vault read-only protection / group
completeness / Firecrawl key pool compaction / cloud sandbox provider keys &
rotation confirmation / marketplace URL rebind / prerequisite capabilities,
encrypts via ``pgcrypto``, bumps ``revision``, and appends to the append-only
``dalton_deployment_settings_audit`` table.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from psycopg.errors import ExternalRoutineInvocationException

from src.dalton.capabilities import CapabilityId, effective_capabilities
from src.dalton.deployment_credentials import catalog as dc_catalog
from src.dalton.deployment_credentials.catalog import (
    APNS_BUNDLE_IDS_KEY,
    APNS_KEY_ID_KEY,
    APNS_PRIVATE_KEY_KEY,
    APNS_TEAM_ID_KEY,
    BRAND_NAME_KEY,
    CREDENTIAL_GROUP_SPECS,
    DALTON_ASSIST_FALLBACK_MODEL_KEY,
    DALTON_CAP_CHANNEL_DISCORD_KEY,
    DALTON_CAP_CHANNEL_FEISHU_KEY,
    DALTON_CAP_CHANNEL_GATEWAY_KEY,
    DALTON_CAP_CHANNEL_WEIXIN_KEY,
    DALTON_CAP_COLLEAGUE_SHARING_KEY,
    DALTON_CAP_CONVERSATION_ARCHIVE_KEY,
    DALTON_CAP_FEISHU_CALENDAR_KEY,
    DALTON_CAP_FEISHU_MAIL_KEY,
    DALTON_CAP_GOOGLE_CALENDAR_KEY,
    DALTON_CAP_GOOGLE_GMAIL_KEY,
    DALTON_CAP_TRANSCRIPTION_KEY,
    DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY,
    DALTON_DISABLED_PROVIDERS_KEY,
    DALTON_DISCORD_APPLICATION_ID_KEY,
    DALTON_DISCORD_BOT_TOKEN_KEY,
    DALTON_EMBED_MAX_CONCURRENCY_KEY,
    DALTON_EMBEDDING_API_KEY,
    DALTON_EMBEDDING_API_MODEL_KEY,
    DALTON_EMBEDDING_BASE_URL_KEY,
    DALTON_EMBEDDING_DIMENSIONS_KEY,
    DALTON_EMBEDDING_MODEL_KEY,
    DALTON_EMBEDDING_PROVIDER_KEY,
    DALTON_EMBEDDING_TASK_TYPE_DOC_KEY,
    DALTON_EMBEDDING_TASK_TYPE_QUERY_KEY,
    DALTON_INVITE_EMAIL_DOMAIN_KEY,
    DALTON_TIMEZONE_KEY,
    DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY,
    DALTON_WHISPER_ALLOW_NO_AUTH_KEY,
    DALTON_WHISPER_API_BASE_URL_KEY,
    DALTON_WHISPER_API_KEY,
    DALTON_WHISPER_MODEL_KEY,
    DALTON_WHISPER_RESPONSE_FORMAT_KEY,
    DAYTONA_API_KEY,
    E2B_API_KEY,
    FEISHU_APP_ID_KEY,
    FEISHU_APP_SECRET_KEY,
    FEISHU_SEND_CARD_TIMEOUT_S_KEY,
    FIRECRAWL_API_KEY,
    GEMINI_API_KEY,
    GOOGLE_OAUTH_CLIENT_ID_KEY,
    GOOGLE_OAUTH_CLIENT_SECRET_KEY,
    MAX_FIRECRAWL_WEB_POOL_SIZE,
    OPENAI_API_KEY,
    PLUGIN_MARKETPLACE_TOKEN_KEY,
    PLUGIN_MARKETPLACE_URL_KEY,
    SANDBOX_PROVIDER_KEY,
    SEC_USER_AGENT_KEY,
    WEB_BASE_URL_KEY,
    DaltonDeploymentFieldSpec,
    allowed_db_setting_names,
    firecrawl_slot_key,
    get_credential_group_spec,
    get_field_spec,
    get_in_memory_model_config,
    is_field_owner_enabled,
    is_firecrawl_pool_key,
    is_owner_filter_active,
    parse_firecrawl_slot,
    writable_field_names,
)
from src.dalton.deployment_credentials.redirect_uri import google_redirect_uri_eligible
from src.dalton.deployment_credentials.snapshot import (
    _evaluate_group_from_mapping,
    _validate_credential_value,
    get_applied_revision,
    locked_env_key_for_group,
    mark_applied_revision,
    read_group_raw_values_from_env,
    resolve_firecrawl_key_pool,
    validate_discord_application_id_value,
    validate_discord_bot_token_value,
)
from src.dalton.deployment_credentials.worker_status import aggregate_worker_applied_state
from src.dalton.profile import DeploymentProfile, parse_env_bool, resolve_profile
from src.dalton.sec_identity import validate_sec_user_agent_value
from src.dalton.settings import get_dalton_public_app_url
from src.dalton.transcription_service.whisper_worker import (
    is_official_openai_whisper_base_url,
)
from src.config.encryption import encryption_configured, get_encryption_key
from src.server.database.pool import get_db_connection
from src.server.services.setup_settings import environment as setup_env

logger = logging.getLogger(__name__)

_MAX_VALUE_LENGTH = 4096
_MAX_BRAND_NAME_LENGTH = 80
_ADVISORY_LOCK_KEY = "dalton_deployment_settings"
_CLOUD_SANDBOX_KEY_BY_PROVIDER: dict[str, str] = {
    "daytona": DAYTONA_API_KEY,
    "e2b": E2B_API_KEY,
}
_CLOUD_SANDBOX_PROVIDERS = frozenset(_CLOUD_SANDBOX_KEY_BY_PROVIDER.keys())
_VALID_SANDBOX_PROVIDERS = frozenset({"docker", "daytona", "e2b"})

_DOMAIN_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_PROVIDER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_APNS_ID_RE = re.compile(r"^[A-Za-z0-9]{10}$")
_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_INT_DIGITS_RE = re.compile(r"^[0-9]+$")


class DeploymentSettingValidationError(ValueError):
    """Structured 422 validation error carrying only ``setting_name`` and reason codes (zero raw values)."""

    def __init__(self, errors: list[dict[str, str]]) -> None:
        super().__init__("Deployment settings validation failed")
        self.errors = errors


class DeploymentSettingConflictError(RuntimeError):
    """Structured 409 conflict error (``revision_conflict`` / ``env_locked`` / ``cloud_computers_reconnect_at_risk``)."""

    def __init__(
        self,
        code: str,
        *,
        setting_name: str | None = None,
        current_revision: int | None = None,
        affected_computers: int | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.setting_name = setting_name
        self.current_revision = current_revision
        self.affected_computers = affected_computers


class DeploymentSettingEncryptionUnavailableError(RuntimeError):
    """Raised when ``BYOK_ENCRYPTION_KEY`` is missing during a write."""

    code = "encryption_key_unconfigured"


class DeploymentSettingCatalogUnavailableError(RuntimeError):
    """Raised with 503 when the team model catalog is unavailable for an LLM-field write or probe."""

    code = "team_model_catalog_unavailable"


@dataclass(frozen=True)
class WriteResult:
    """Result returned after committing a deployment settings transaction."""

    revision: int
    changed_names: tuple[str, ...]
    pending_apply: bool = False
    warnings: tuple[str, ...] = ()


def _col(row: Any, index: int, key: str) -> Any:
    """Extract a column from either a tuple row or a psycopg ``dict_row``."""
    if isinstance(row, Mapping):
        return row.get(key)
    return row[index]


def _secret_fingerprint(enc_key: str, plaintext: str) -> str:
    """Compute the 12-hex-character ``HMAC-SHA256(BYOK_ENCRYPTION_KEY, plaintext)[:12]`` audit fingerprint."""
    return hmac.new(
        enc_key.encode("utf-8"),
        plaintext.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:12]


def _is_valid_dns_hostname(hostname: str) -> bool:
    """Validate an ASCII DNS hostname per RFC 1035 / RFC 1123 label rules."""
    if not hostname:
        return False
    candidate = hostname.lower()
    if len(candidate) > 253 or not _DOMAIN_RE.fullmatch(candidate):
        return False
    if candidate.rsplit(".", 1)[-1].isdigit():
        return False
    return True


def validate_marketplace_url(raw_url: str) -> tuple[str | None, str | None]:
    """Validate that a marketplace URL is pure HTTPS without userinfo, query, or fragment,
    uses a valid DNS hostname, and matches a forge repository or direct archive URL
    supported by the plugin fetcher (§2.3).

    Returns ``(normalized_url, error_reason)``.
    """
    from src.server.services.plugins.fetch import normalize_forge_url

    stripped = raw_url.strip()
    if not stripped:
        return None, None
    if len(stripped) > _MAX_VALUE_LENGTH:
        return None, "value_too_long"
    if any(ch.isspace() or ch == "\x00" for ch in stripped) or not stripped.isprintable():
        return None, "non_printable"
    try:
        parts = urlsplit(stripped)
    except ValueError:
        return None, "invalid_marketplace_url"
    if parts.username is not None or parts.password is not None:
        return None, "url_contains_userinfo"
    if parts.scheme.lower() != "https" or not parts.hostname or not _is_valid_dns_hostname(parts.hostname):
        return None, "invalid_marketplace_url"
    try:
        port = parts.port
    except ValueError:
        return None, "invalid_marketplace_url"
    if port is not None and not (1 <= port <= 65535):
        return None, "invalid_marketplace_url"
    if parts.query or parts.fragment or "?" in stripped or "#" in stripped:
        return None, "invalid_marketplace_url"
    try:
        normalize_forge_url(stripped)
    except ValueError:
        return None, "invalid_marketplace_url"
    return stripped, None


def validate_marketplace_url_and_token(
    raw_url: str | None,
    raw_token: str | None,
) -> tuple[str | None, str | None, str | None]:
    """Validate the combined plugin marketplace URL + optional token rules shared by PUT and probe.

    Returns ``(validated_url, setting_name_on_error, error_reason)``:
    - Token present without URL -> ``(None, PLUGIN_MARKETPLACE_URL_KEY, "incomplete_credential_group")``
    - URL invalid -> ``(None, PLUGIN_MARKETPLACE_URL_KEY, url_err)``
    - Token present with non-GitHub-repo URL (e.g. GitLab repo or direct archive)
      -> ``(None, PLUGIN_MARKETPLACE_TOKEN_KEY, "token_requires_github_repo")``
    - Valid -> ``(validated_url, None, None)``
    """
    from src.server.services.plugins.fetch import forge_repository

    has_token = bool(isinstance(raw_token, str) and raw_token.strip())
    has_url = bool(isinstance(raw_url, str) and raw_url.strip())

    if has_token and not has_url:
        return None, PLUGIN_MARKETPLACE_URL_KEY, "incomplete_credential_group"
    if not has_url:
        return None, None, None

    validated_url, url_err = validate_marketplace_url(raw_url or "")
    if url_err is not None or validated_url is None:
        return None, PLUGIN_MARKETPLACE_URL_KEY, url_err or "invalid_marketplace_url"

    if has_token:
        repo_info = forge_repository(validated_url)
        if repo_info is None or not repo_info[0].lower().startswith("https://github.com/"):
            return None, PLUGIN_MARKETPLACE_TOKEN_KEY, "token_requires_github_repo"

    return validated_url, None, None


def validate_web_base_url(raw_url: str) -> tuple[str | None, str | None]:
    """Validate ``WEB_BASE_URL`` as an ``http://`` or ``https://`` base URL without userinfo/query/fragment."""
    stripped = raw_url.strip()
    if not stripped:
        return None, None
    if len(stripped) > _MAX_VALUE_LENGTH:
        return None, "value_too_long"
    if any(ch.isspace() or ch == "\x00" for ch in stripped) or not stripped.isprintable():
        return None, "non_printable"
    try:
        parts = urlsplit(stripped)
    except ValueError:
        return None, "invalid_web_base_url"
    if parts.username is not None or parts.password is not None:
        return None, "url_contains_userinfo"
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return None, "invalid_web_base_url"
    host = parts.hostname.lower()
    if host != "localhost":
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if not _is_valid_dns_hostname(host):
                return None, "invalid_web_base_url"
    try:
        port = parts.port
    except ValueError:
        return None, "invalid_web_base_url"
    if port is not None and not (1 <= port <= 65535):
        return None, "invalid_web_base_url"
    if parts.query or parts.fragment or "?" in stripped or "#" in stripped:
        return None, "invalid_web_base_url"
    return stripped.rstrip("/"), None


def validate_endpoint_base_url(raw_url: str) -> tuple[str | None, str | None]:
    """Validate an LLM / embedding / Whisper custom base URL via ``egress_policy.canonicalize_endpoint``.

    Rejects userinfo, query strings, fragments, control characters, traversal markers, and
    non-http(s) schemes. Never echoes raw input in error reasons.
    """
    from src.dalton.llm.egress_policy import canonicalize_endpoint

    stripped = raw_url.strip()
    if not stripped:
        return None, None
    if len(stripped) > _MAX_VALUE_LENGTH:
        return None, "value_too_long"
    if any(ch.isspace() or ch == "\x00" for ch in stripped) or not stripped.isprintable():
        return None, "non_printable"
    try:
        parts = urlsplit(stripped)
    except ValueError:
        return None, "invalid_base_url"
    if parts.username is not None or parts.password is not None:
        return None, "url_contains_userinfo"
    if parts.query or parts.fragment or "?" in stripped or "#" in stripped:
        return None, "invalid_base_url"
    if canonicalize_endpoint(stripped) is None:
        return None, "invalid_base_url"
    return stripped.rstrip("/"), None


def canonical_endpoint_for_compare(
    url: str | None,
    *,
    default_url: str | None = None,
) -> str:
    """Normalize an endpoint URL for before/after equality checks (shared by store & probes)."""
    from src.dalton.llm.egress_policy import canonical_url_key

    raw = str(url or "").strip() or str(default_url or "").strip()
    if not raw:
        return ""
    canonical = canonical_url_key(raw)
    if canonical is not None:
        return canonical
    return raw.rstrip("/")


def _validate_apns_private_key_pem(pem_text: str) -> bool:
    """Validate in-memory that ``pem_text`` is a valid ECDSA P-256 private key PEM."""
    try:
        key = serialization.load_pem_private_key(pem_text.encode("utf-8"), password=None)
    except Exception:
        return False
    return isinstance(key, ec.EllipticCurvePrivateKey) and isinstance(key.curve, ec.SECP256R1)


def _resolve_in_memory_dalton_meta() -> Mapping[str, Any]:
    """Return ``dalton_meta`` from the in-memory compiled catalog with zero sync DB I/O."""
    from src.dalton.services.team_model_catalog.compiled import current_catalog

    compiled = current_catalog()
    return compiled.dalton_meta if isinstance(compiled.dalton_meta, Mapping) else {}


def _validate_assist_fallback_models(raw: str) -> tuple[str | None, str | None]:
    """Validate comma-separated assist fallback models against non-contributor catalog entries."""
    from src.dalton.llm.role_policy import is_forbidden_for_roles
    from src.dalton.services.team_model_catalog.billing import (
        _SCOPED_DALTON_META,
        bind_billing_dalton_meta,
    )

    items = [m.strip() for m in raw.split(",") if m.strip()]
    if not items:
        return None, None

    try:
        catalog_models = get_in_memory_model_config().llm_config
    except Exception:
        catalog_models = {}

    def _check_items() -> tuple[str | None, str | None]:
        deduped: list[str] = []
        seen: set[str] = set()
        for item in items:
            if is_forbidden_for_roles(item):
                return None, "forbidden_model_variant"
            if catalog_models and item not in catalog_models:
                return None, "unknown_model"
            if item not in seen:
                seen.add(item)
                deduped.append(item)
        return ",".join(deduped), None

    if _SCOPED_DALTON_META.get() is not None:
        return _check_items()
    with bind_billing_dalton_meta(_resolve_in_memory_dalton_meta()):
        return _check_items()


def _drop_incomplete_failed_groups(
    values: dict[str, str],
    failed_names: set[str],
) -> None:
    """Strip entire ``pair_required=True`` groups when any member key failed decryption."""
    if not failed_names:
        return
    for group_name, group_spec in CREDENTIAL_GROUP_SPECS.items():
        if not group_spec.pair_required:
            continue
        if failed_names & set(group_spec.keys):
            for key in group_spec.keys:
                values.pop(key, None)
            logger.warning(
                "Dropped incomplete credential group %s after row decryption failure",
                group_name,
            )


async def _decrypt_rows_in_transaction(
    conn: Any,
    cur: Any,
    names: list[str],
) -> tuple[dict[str, str], set[str]]:
    """Decrypt each row in ``names`` inside its own nested SAVEPOINT on ``conn``."""
    if not names:
        return {}, set()
    if not encryption_configured():
        logger.warning(
            "Saved deployment settings are ignored: BYOK_ENCRYPTION_KEY is not set"
        )
        return {}, set()
    enc_key = get_encryption_key()
    decrypted: dict[str, str] = {}
    failed_names: set[str] = set()
    for name in names:
        try:
            async with conn.transaction():
                await cur.execute(
                    "SELECT pgp_sym_decrypt(value, %s) AS plaintext "
                    "FROM deployment_settings WHERE name = %s",
                    (enc_key, name),
                )
                row = await cur.fetchone()
        except ExternalRoutineInvocationException as exc:
            failed_names.add(name)
            logger.warning(
                "Deployment setting %s failed decryption (%s); ignoring row",
                name,
                type(exc).__name__,
            )
            continue
        if row is not None:
            plaintext = _col(row, 0, "plaintext")
            if isinstance(plaintext, str):
                decrypted[name] = plaintext
    _drop_incomplete_failed_groups(decrypted, failed_names)
    return decrypted, failed_names


async def read_settings_snapshot_detailed(
    *,
    conn: Any = None,
) -> tuple[int, dict[str, str], dict[str, datetime]]:
    """Read ``(revision, decrypted_values, updated_at_by_name)`` in one REPEATABLE READ snapshot.

    Restricts returned rows to ``allowed_db_setting_names()``.
    """

    async def _run(db_conn: Any) -> tuple[int, dict[str, str], dict[str, datetime]]:
        async with db_conn.transaction():
            async with db_conn.cursor() as cur:
                await cur.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                )
                await cur.execute(
                    "SELECT revision FROM dalton_deployment_settings_meta WHERE singleton = TRUE"
                )
                meta_row = await cur.fetchone()
                revision = int(_col(meta_row, 0, "revision")) if meta_row is not None else 0

                await cur.execute(
                    "SELECT name, updated_at FROM deployment_settings ORDER BY name"
                )
                name_rows = await cur.fetchall()
                allowed = allowed_db_setting_names()
                names: list[str] = []
                updated_at_map: dict[str, datetime] = {}
                for r in name_rows or ():
                    key = str(_col(r, 0, "name"))
                    if key not in allowed:
                        continue
                    ts = _col(r, 1, "updated_at")
                    names.append(key)
                    if isinstance(ts, datetime):
                        updated_at_map[key] = ts

                values, _failed = await _decrypt_rows_in_transaction(db_conn, cur, names)
                valid_timestamps = {k: v for k, v in updated_at_map.items() if k in values}
                return revision, values, valid_timestamps

    if conn is not None:
        return await _run(conn)
    async with get_db_connection() as owned:
        return await _run(owned)


async def read_settings_snapshot(*, conn: Any = None) -> tuple[int, dict[str, str]]:
    """Read ``(revision, decrypted_values)`` in one ``REPEATABLE READ READ ONLY`` transaction."""
    revision, values, _updated_at = await read_settings_snapshot_detailed(conn=conn)
    return revision, values


async def query_existing_cloud_computer_counts(cur: Any) -> dict[str, int]:
    """Count non-deleted Daytona and E2B computers with a bound ``provider_ref``."""
    counts = {"daytona": 0, "e2b": 0}
    await cur.execute(
        """
        SELECT kind, COUNT(*) AS cnt
        FROM computers
        WHERE kind IN ('daytona', 'e2b')
          AND status <> 'deleted'
          AND provider_ref IS NOT NULL
        GROUP BY kind
        """
    )
    rows = await cur.fetchall()
    for row in rows or ():
        kind = str(_col(row, 0, "kind") or "").strip().lower()
        cnt = _col(row, 1, "cnt")
        if kind in counts and isinstance(cnt, int):
            counts[kind] = cnt
    return counts


async def read_existing_cloud_computer_counts(*, conn: Any = None) -> dict[str, int]:
    """Read existing cloud computer counts outside a write transaction (for ``GET`` metadata)."""
    async def _run(db_conn: Any) -> dict[str, int]:
        async with db_conn.cursor() as cur:
            return await query_existing_cloud_computer_counts(cur)

    if conn is not None:
        return await _run(conn)
    async with get_db_connection() as owned:
        return await _run(owned)


def _build_candidate_sandbox_config(
    merged_env: Mapping[str, str],
    *,
    config_data: dict[str, Any] | None = None,
) -> Any:
    """Build a runtime-equivalent ``SandboxConfig`` against an explicit candidate ``merged_env``."""
    from harness.config.file_utils import load_agent_config
    from harness.config.utils import create_sandbox_config

    cfg = load_agent_config() if config_data is None else config_data
    return create_sandbox_config(cfg, autodetect=False, environ=merged_env)


def compute_required_cloud_providers(
    merged_env: Mapping[str, str],
    *,
    config_data: dict[str, Any] | None = None,
) -> tuple[str, ...]:
    """Return cloud providers (``daytona``, ``e2b``) that are creatable under ``merged_env`` + YAML.

    Uses the same ``create_sandbox_config`` + ``creatable_providers`` path as runtime so
    both the effective default ``provider`` and every cloud provider listed in YAML
    ``sandbox.offered_providers`` are evaluated identically (zero existing instances included, §2.3).
    """
    sandbox = _build_candidate_sandbox_config(merged_env, config_data=config_data)
    return tuple(
        kind
        for kind in sandbox.creatable_providers(environ=merged_env)
        if kind in _CLOUD_SANDBOX_PROVIDERS
    )


def _missing_cloud_provider_key_errors(
    merged_env: Mapping[str, str],
    *,
    config_data: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Run the runtime ``CredentialedSandboxConfig.require_api_key()`` check on all creatable cloud providers."""
    from harness.config.core import CredentialedSandboxConfig

    sandbox = _build_candidate_sandbox_config(merged_env, config_data=config_data)
    errors: list[dict[str, str]] = []
    for kind in sandbox.creatable_providers(environ=merged_env):
        if kind not in _CLOUD_SANDBOX_PROVIDERS:
            continue
        settings = sandbox.settings_for(kind)
        if not isinstance(settings, CredentialedSandboxConfig):
            continue
        try:
            settings.require_api_key()
        except ValueError:
            errors.append(
                {
                    "setting_name": _CLOUD_SANDBOX_KEY_BY_PROVIDER[kind],
                    "reason": "active_sandbox_provider_key_required",
                    "provider": kind,
                }
            )
    return errors


def _build_merged_env_for_validation(
    merged_rows: Mapping[str, str],
    at_start: Mapping[str, str],
) -> dict[str, str]:
    """Construct the merged environment snapshot for transactional validation without mutating ``os.environ``."""
    eff = setup_env.effective_values(merged_rows)
    # Preserve an explicitly chosen SANDBOX_PROVIDER in merged_rows even if its key is
    # missing so our validator rejects switching to an unkeyed cloud provider with 422.
    if not setup_env.set_outside_app(SANDBOX_PROVIDER_KEY):
        if SANDBOX_PROVIDER_KEY in merged_rows:
            eff[SANDBOX_PROVIDER_KEY] = merged_rows[SANDBOX_PROVIDER_KEY]
        else:
            eff[SANDBOX_PROVIDER_KEY] = at_start.get(SANDBOX_PROVIDER_KEY) or None
    # Reuse alias-normalized env values for alias-bearing groups (e.g. GOOGLE_API_KEY ->
    # GEMINI_API_KEY, DALTON_TRANSCRIPTION_ENABLED -> DALTON_CAP_TRANSCRIPTION) so
    # transactional validation infers the exact same provider/flags as runtime.
    alias_groups: tuple[str, ...] = ("gemini_llm", "transcription")
    alias_env_values: dict[str, str] = {}
    for alias_group in alias_groups:
        if locked_env_key_for_group(alias_group, at_start) is not None:
            alias_env_values.update(read_group_raw_values_from_env(alias_group, at_start))
    for key in (
        DAYTONA_API_KEY,
        E2B_API_KEY,
        DALTON_DISABLED_PROVIDERS_KEY,
        DALTON_CAP_GOOGLE_CALENDAR_KEY,
        DALTON_CAP_GOOGLE_GMAIL_KEY,
        DALTON_CAP_FEISHU_CALENDAR_KEY,
        DALTON_CAP_FEISHU_MAIL_KEY,
        DALTON_CAP_COLLEAGUE_SHARING_KEY,
        DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY,
        DALTON_CAP_CHANNEL_GATEWAY_KEY,
        DALTON_CAP_CHANNEL_FEISHU_KEY,
        DALTON_CAP_CHANNEL_DISCORD_KEY,
        DALTON_CAP_CHANNEL_WEIXIN_KEY,
        FEISHU_APP_ID_KEY,
        FEISHU_APP_SECRET_KEY,
        DALTON_DISCORD_BOT_TOKEN_KEY,
        DALTON_DISCORD_APPLICATION_ID_KEY,
        OPENAI_API_KEY,
        GEMINI_API_KEY,
        DALTON_CAP_CONVERSATION_ARCHIVE_KEY,
        DALTON_EMBEDDING_PROVIDER_KEY,
        DALTON_EMBEDDING_MODEL_KEY,
        DALTON_EMBEDDING_API_MODEL_KEY,
        DALTON_EMBEDDING_DIMENSIONS_KEY,
        DALTON_EMBEDDING_API_KEY,
        DALTON_EMBEDDING_TASK_TYPE_DOC_KEY,
        DALTON_EMBEDDING_TASK_TYPE_QUERY_KEY,
        DALTON_EMBED_MAX_CONCURRENCY_KEY,
        DALTON_CAP_TRANSCRIPTION_KEY,
        DALTON_WHISPER_API_KEY,
        DALTON_WHISPER_MODEL_KEY,
        DALTON_WHISPER_RESPONSE_FORMAT_KEY,
        DALTON_WHISPER_ALLOW_NO_AUTH_KEY,
    ):
        if key in alias_env_values:
            eff[key] = alias_env_values[key]
        elif setup_env.set_outside_app(key):
            eff[key] = at_start.get(key)
        elif key in merged_rows:
            eff[key] = merged_rows[key]
        else:
            eff[key] = None
    return setup_env.environ_with(eff)


def _normalize_single_value(
    name: str,
    raw: Any,
    spec: DaltonDeploymentFieldSpec,
) -> tuple[str | None, str | None]:
    """Normalize one submitted value according to ``spec.input_kind`` and field-specific rules.

    Returns ``(normalized_or_none, error_reason_or_none)``. Never echoes raw input.
    """
    if raw is None:
        return None, None

    if spec.input_kind == "boolean":
        if isinstance(raw, bool):
            return ("true" if raw else "false"), None
        if isinstance(raw, str):
            cleaned = raw.strip().lower()
            if cleaned in ("true", "false"):
                return cleaned, None
        return None, "non_printable"

    if spec.input_kind == "boolean_one":
        if isinstance(raw, bool):
            return ("1" if raw else None), None
        if isinstance(raw, str):
            cleaned = raw.strip().lower()
            if cleaned in ("1", "true"):
                return "1", None
            if cleaned in ("0", "false", ""):
                return None, None
        return None, "non_printable"

    if not isinstance(raw, str):
        return None, "non_printable"

    if name == APNS_PRIVATE_KEY_KEY:
        normalized_pem = raw.replace("\\n", "\n").strip()
        if not normalized_pem:
            return None, None
        if len(normalized_pem) > _MAX_VALUE_LENGTH:
            return None, "value_too_long"
        if "\x00" in normalized_pem or any(
            (not ch.isprintable() and ch not in ("\n", "\r", "\t"))
            for ch in normalized_pem
        ):
            return None, "non_printable"
        if not _validate_apns_private_key_pem(normalized_pem):
            return None, "invalid_apns_private_key"
        return normalized_pem, None

    if name == SEC_USER_AGENT_KEY:
        return validate_sec_user_agent_value(raw)

    if name == DALTON_DISCORD_BOT_TOKEN_KEY:
        if raw.lstrip().lower().startswith("bot "):
            return None, "invalid_discord_bot_token"
        stripped_tok = raw.strip()
        if not stripped_tok:
            return None, None
        if len(stripped_tok) > _MAX_VALUE_LENGTH:
            return None, "value_too_long"
        cleaned_tok, tok_invalid = validate_discord_bot_token_value(raw)
        if tok_invalid or cleaned_tok is None:
            return None, "invalid_discord_bot_token"
        return cleaned_tok, None

    stripped = raw.strip()
    if not stripped:
        return None, None

    if len(stripped) > _MAX_VALUE_LENGTH:
        return None, "value_too_long"

    if name == DALTON_DISCORD_APPLICATION_ID_KEY:
        cleaned_app_id, app_id_invalid = validate_discord_application_id_value(stripped)
        if app_id_invalid or cleaned_app_id is None:
            return None, "invalid_discord_application_id"
        return cleaned_app_id, None

    if name == FEISHU_SEND_CARD_TIMEOUT_S_KEY:
        if any(ch.isspace() or ch == "\x00" for ch in stripped) or not stripped.isprintable():
            return None, "invalid_number_range"
        try:
            timeout_val = float(stripped)
        except ValueError:
            return None, "invalid_number_range"
        if not math.isfinite(timeout_val) or timeout_val < 1.0 or timeout_val > 300.0:
            return None, "invalid_number_range"
        return stripped, None

    if name == DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY:
        if not _INT_DIGITS_RE.fullmatch(stripped):
            return None, "invalid_number_range"
        max_accounts = int(stripped)
        if max_accounts < 1 or max_accounts > 5000:
            return None, "invalid_number_range"
        return str(max_accounts), None

    if name == WEB_BASE_URL_KEY:
        return validate_web_base_url(stripped)

    if name == DALTON_EMBEDDING_PROVIDER_KEY:
        from src.dalton.embeddings.config import SUPPORTED_EMBEDDING_PROVIDERS

        lowered = stripped.lower()
        if lowered not in SUPPORTED_EMBEDDING_PROVIDERS:
            return None, "invalid_embedding_provider"
        return lowered, None

    if name == DALTON_EMBEDDING_DIMENSIONS_KEY:
        from src.dalton.embeddings.config import MAX_EMBEDDING_DIMENSIONS

        if not _INT_DIGITS_RE.fullmatch(stripped):
            return None, "invalid_number_range"
        dims = int(stripped)
        if dims < 1 or dims > MAX_EMBEDDING_DIMENSIONS:
            return None, "invalid_number_range"
        return str(dims), None

    if name == DALTON_EMBED_MAX_CONCURRENCY_KEY:
        from src.dalton.embeddings.client import MAX_DIRECT_CONCURRENCY_UPPER_BOUND

        if not _INT_DIGITS_RE.fullmatch(stripped):
            return None, "invalid_number_range"
        concurrency = int(stripped)
        if concurrency < 1 or concurrency > MAX_DIRECT_CONCURRENCY_UPPER_BOUND:
            return None, "invalid_number_range"
        return str(concurrency), None

    if name in (DALTON_EMBEDDING_TASK_TYPE_DOC_KEY, DALTON_EMBEDDING_TASK_TYPE_QUERY_KEY):
        cleaned_tt, tt_invalid = _validate_credential_value(stripped)
        if tt_invalid or cleaned_tt is None:
            return None, "invalid_embedding_task_type"
        return cleaned_tt.upper(), None

    if name == PLUGIN_MARKETPLACE_URL_KEY:
        return validate_marketplace_url(stripped)

    if name == SANDBOX_PROVIDER_KEY:
        lowered = stripped.lower()
        if lowered not in _VALID_SANDBOX_PROVIDERS:
            return None, "invalid_sandbox_provider"
        return lowered, None

    if name == BRAND_NAME_KEY:
        if "\x00" in stripped or not stripped.isprintable():
            return None, "non_printable"
        if len(stripped) > _MAX_BRAND_NAME_LENGTH:
            return None, "value_too_long"
        return stripped, None

    if name == DALTON_TIMEZONE_KEY:
        if "\x00" in stripped or not stripped.isprintable():
            return None, "non_printable"
        try:
            ZoneInfo(stripped)
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            return None, "invalid_timezone"
        return stripped, None

    if name == DALTON_INVITE_EMAIL_DOMAIN_KEY:
        lowered = stripped.lower()
        if len(lowered) > 253 or not _DOMAIN_RE.fullmatch(lowered):
            return None, "invalid_domain"
        return lowered, None

    if name == DALTON_DISABLED_PROVIDERS_KEY:
        if "\x00" in stripped or not stripped.isprintable():
            return None, "non_printable"
        tokens = [p.strip() for p in stripped.split(",") if p.strip()]
        if not tokens:
            return None, None
        deduped: list[str] = []
        seen: set[str] = set()
        for tok in tokens:
            if not _PROVIDER_ID_RE.fullmatch(tok):
                return None, "invalid_provider_id"
            if tok not in seen:
                seen.add(tok)
                deduped.append(tok)
        return ",".join(deduped), None

    if name == DALTON_ASSIST_FALLBACK_MODEL_KEY:
        if "\x00" in stripped or not stripped.isprintable():
            return None, "non_printable"
        return _validate_assist_fallback_models(stripped)

    if name in (APNS_KEY_ID_KEY, APNS_TEAM_ID_KEY):
        if not _APNS_ID_RE.fullmatch(stripped):
            return None, "invalid_apns_id"
        return stripped, None

    if name == APNS_BUNDLE_IDS_KEY:
        if "\x00" in stripped or not stripped.isprintable():
            return None, "non_printable"
        bundles = [b.strip() for b in stripped.split(",") if b.strip()]
        if not bundles:
            return None, None
        deduped_bundles: list[str] = []
        seen_bundles: set[str] = set()
        for b in bundles:
            if not _BUNDLE_ID_RE.fullmatch(b):
                return None, "invalid_bundle_id"
            if b not in seen_bundles:
                seen_bundles.add(b)
                deduped_bundles.append(b)
        return ",".join(deduped_bundles), None

    if spec.credential_group:
        cleaned, is_invalid = _validate_credential_value(stripped)
        if is_invalid or cleaned is None:
            return None, "non_printable"
        return cleaned, None

    if spec.input_kind == "textarea":
        if "\x00" in stripped or any(
            (not ch.isprintable() and ch not in ("\n", "\r", "\t")) for ch in stripped
        ):
            return None, "non_printable"
    else:
        if "\x00" in stripped or not stripped.isprintable():
            return None, "non_printable"

    return stripped, None


def _validate_and_normalize_changes(
    changes: Mapping[str, Any],
    *,
    profile: DeploymentProfile,
) -> dict[str, str | None]:
    """Validate allowlist and field values without ever including raw values or unknown keys in errors."""
    allowed = writable_field_names(profile=profile, include_inactive_llm=True)
    errors: list[dict[str, str]] = []
    normalized: dict[str, str | None] = {}

    for name, raw in changes.items():
        if is_firecrawl_pool_key(name):
            errors.append(
                {
                    "setting_name": FIRECRAWL_API_KEY,
                    "reason": "use_key_pools_field",
                }
            )
            continue
        if name not in allowed:
            errors.append({"setting_name": "_unknown", "reason": "unknown_setting"})
            continue
        spec = get_field_spec(name, profile=profile, include_inactive_llm=True)
        if spec is None:
            errors.append({"setting_name": "_unknown", "reason": "unknown_setting"})
            continue
        value, reason = _normalize_single_value(name, raw, spec)
        if reason is not None:
            errors.append({"setting_name": name, "reason": reason})
            continue
        normalized[name] = value

    if errors:
        raise DeploymentSettingValidationError(errors)
    return normalized


def _validate_key_pools_shape(
    key_pools: Mapping[str, Any] | None,
) -> list[dict[str, Any]] | None:
    """Validate ``PUT.key_pools`` structure before entering the DB transaction.

    Returns ``None`` when ``firecrawl_keys`` is not present, or a validated list of
    slot descriptors ``({"keep_slot": int} | {"value": str})``.
    """
    if key_pools is None:
        return None
    if not isinstance(key_pools, Mapping):
        raise DeploymentSettingValidationError(
            [{"setting_name": "_body", "reason": "non_printable"}]
        )
    if not key_pools:
        return None

    errors: list[dict[str, str]] = []
    for pool_name in key_pools:
        if pool_name != "firecrawl_keys":
            errors.append({"setting_name": "_unknown", "reason": "unknown_setting"})
    if errors:
        raise DeploymentSettingValidationError(errors)

    raw_pool = key_pools["firecrawl_keys"]
    if raw_pool is None:
        return []
    if not isinstance(raw_pool, list):
        raise DeploymentSettingValidationError(
            [{"setting_name": FIRECRAWL_API_KEY, "reason": "non_printable"}]
        )
    if len(raw_pool) > MAX_FIRECRAWL_WEB_POOL_SIZE:
        raise DeploymentSettingValidationError(
            [{"setting_name": FIRECRAWL_API_KEY, "reason": "pool_size_exceeded"}]
        )

    parsed: list[dict[str, Any]] = []
    for item in raw_pool:
        if not isinstance(item, Mapping):
            errors.append({"setting_name": FIRECRAWL_API_KEY, "reason": "non_printable"})
            continue
        has_keep = "keep_slot" in item and item.get("keep_slot") is not None
        has_val = "value" in item and item.get("value") is not None
        has_src_rev_key = "source_revision" in item
        has_src_rev = has_src_rev_key and item.get("source_revision") is not None
        extra_keys = set(item.keys()) - {"keep_slot", "value", "source_revision"}
        if extra_keys or (has_keep and has_val) or (not has_keep and not has_val):
            errors.append({"setting_name": FIRECRAWL_API_KEY, "reason": "invalid_slot_reference"})
            continue
        if has_val and has_src_rev_key:
            errors.append({"setting_name": FIRECRAWL_API_KEY, "reason": "invalid_slot_reference"})
            continue
        if has_keep:
            slot = item["keep_slot"]
            if not isinstance(slot, int) or isinstance(slot, bool) or slot < 1 or slot > MAX_FIRECRAWL_WEB_POOL_SIZE:
                errors.append({"setting_name": FIRECRAWL_API_KEY, "reason": "invalid_slot_reference"})
                continue
            if not has_src_rev:
                errors.append({"setting_name": FIRECRAWL_API_KEY, "reason": "invalid_slot_reference"})
                continue
            src_rev = item["source_revision"]
            if not isinstance(src_rev, int) or isinstance(src_rev, bool) or src_rev < 0:
                errors.append(
                    {"setting_name": FIRECRAWL_API_KEY, "reason": "invalid_slot_reference"}
                )
                continue
            parsed.append({"keep_slot": slot, "source_revision": src_rev})
        else:
            raw_val = item["value"]
            if not isinstance(raw_val, str):
                errors.append({"setting_name": FIRECRAWL_API_KEY, "reason": "non_printable"})
                continue
            stripped = raw_val.strip()
            if not stripped:
                errors.append({"setting_name": FIRECRAWL_API_KEY, "reason": "non_printable"})
                continue
            if len(stripped) > _MAX_VALUE_LENGTH:
                errors.append({"setting_name": FIRECRAWL_API_KEY, "reason": "value_too_long"})
                continue
            cleaned, is_invalid = _validate_credential_value(stripped)
            if is_invalid or cleaned is None:
                errors.append({"setting_name": FIRECRAWL_API_KEY, "reason": "non_printable"})
                continue
            parsed.append({"value": cleaned})

    if errors:
        raise DeploymentSettingValidationError(errors)
    return parsed


def _resolve_firecrawl_pool_in_tx(
    pool_ops: list[dict[str, Any]],
    existing_values: Mapping[str, str],
) -> list[str]:
    """Resolve ``keep_slot`` references using the same deduplicated slot map as GET and probes."""
    existing_pool = resolve_firecrawl_key_pool(
        environ_override={},
        saved_rows_override=existing_values,
    )
    existing_slots = list(existing_pool.keys)

    resolved: list[str] = []
    seen: set[str] = set()
    for op in pool_ops:
        if "keep_slot" in op:
            slot = op["keep_slot"]
            if slot < 1 or slot > len(existing_slots):
                raise DeploymentSettingValidationError(
                    [{"setting_name": FIRECRAWL_API_KEY, "reason": "invalid_slot_reference"}]
                )
            val = existing_slots[slot - 1]
        else:
            val = op["value"]
        if val not in seen:
            seen.add(val)
            resolved.append(val)
    return resolved


async def write_settings(
    changes: Mapping[str, Any],
    *,
    expected_revision: int | None,
    actor_user_id: str,
    client_ip: str | None = None,
    profile: DeploymentProfile | None = None,
    key_pools: Mapping[str, Any] | None = None,
    confirm_url_rebind: bool = False,
    confirm_cloud_key_rotation: bool = False,
) -> WriteResult:
    """Validate and commit deployment settings atomically on one DB connection and transaction.

    Follows §2.3 steps 1–6:
    1. Transactional advisory lock ``pg_advisory_xact_lock(hashtext('dalton_deployment_settings'))``
    2. ``FOR UPDATE`` lock on ``dalton_deployment_settings_meta`` + ``expected_revision`` check
    3. ``env_locked`` / ``incomplete_credential_group`` /
       Firecrawl pool compaction / marketplace URL rebind / cloud sandbox key & rotation /
       prerequisite capability checks
    4. Per-row encrypted upsert or ``DELETE``
    5. On substantive changes: ``revision + 1`` and same-transaction append to audit log
    6. Post-commit ``try/except/finally`` local ``apply.refresh()`` and ``follow.publish_changed()``
    """
    active_profile = resolve_profile() if profile is None else profile
    loaded_catalog, catalog_available = (
        await dc_catalog.try_ensure_team_catalog_loaded_for_deployment_credentials()
    )
    if not catalog_available:
        llm_env_keys = dc_catalog.catalog_dependent_llm_env_names()
        touches_catalog_dependent = any(
            k in llm_env_keys
            or (k == DALTON_ASSIST_FALLBACK_MODEL_KEY and changes[k] is not None)
            for k in changes
        )
        if touches_catalog_dependent:
            raise DeploymentSettingCatalogUnavailableError(
                "Team model catalog is temporarily unavailable"
            )
    if DALTON_ASSIST_FALLBACK_MODEL_KEY in changes and changes[DALTON_ASSIST_FALLBACK_MODEL_KEY] is not None:
        from src.dalton.services.team_model_catalog.billing import bind_billing_dalton_meta

        if loaded_catalog is None:
            from src.dalton.database.team_model_catalog import is_conversation_db_pool_open
            from src.dalton.services.team_model_catalog.compiled import confirmed_catalog

            if is_conversation_db_pool_open():
                try:
                    loaded_catalog = await confirmed_catalog(fail_on_db_error=True)
                except Exception as exc:
                    raise DeploymentSettingCatalogUnavailableError(
                        "Team model catalog is temporarily unavailable"
                    ) from exc
        scoped_meta = (
            loaded_catalog.dalton_meta
            if loaded_catalog is not None and isinstance(loaded_catalog.dalton_meta, Mapping)
            else _resolve_in_memory_dalton_meta()
        )
        with bind_billing_dalton_meta(scoped_meta):
            normalized = _validate_and_normalize_changes(changes, profile=active_profile)
    else:
        normalized = _validate_and_normalize_changes(changes, profile=active_profile)
    firecrawl_pool_ops = _validate_key_pools_shape(key_pools)

    if not encryption_configured():
        raise DeploymentSettingEncryptionUnavailableError(
            "BYOK_ENCRYPTION_KEY is not configured"
        )
    enc_key = get_encryption_key()

    def _assert_not_env_locked() -> None:
        at_start = setup_env._snapshot()
        for name in normalized:
            spec = get_field_spec(name, profile=active_profile, include_inactive_llm=True)
            if spec is not None and spec.credential_group:
                if locked_env_key_for_group(spec.credential_group, at_start) is not None:
                    raise DeploymentSettingConflictError("env_locked", setting_name=name)
            if setup_env.set_outside_app(name):
                raise DeploymentSettingConflictError("env_locked", setting_name=name)
        if firecrawl_pool_ops is not None:
            if locked_env_key_for_group("firecrawl_keys", at_start) is not None:
                raise DeploymentSettingConflictError(
                    "env_locked", setting_name=FIRECRAWL_API_KEY
                )

    changed_names: list[str] = []
    new_revision = 0

    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cur:
                # Step 1: serialize all writers via transactional advisory lock.
                await cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (_ADVISORY_LOCK_KEY,),
                )

                # Step 2: lock singleton meta row and verify expected_revision.
                await cur.execute(
                    "SELECT revision FROM dalton_deployment_settings_meta "
                    "WHERE singleton = TRUE FOR UPDATE"
                )
                meta_row = await cur.fetchone()
                if meta_row is None:
                    await cur.execute(
                        "INSERT INTO dalton_deployment_settings_meta (singleton, revision) "
                        "VALUES (TRUE, 0) ON CONFLICT DO NOTHING"
                    )
                    await cur.execute(
                        "SELECT revision FROM dalton_deployment_settings_meta "
                        "WHERE singleton = TRUE FOR UPDATE"
                    )
                    meta_row = await cur.fetchone()
                current_revision = int(_col(meta_row, 0, "revision")) if meta_row is not None else 0

                if expected_revision is None or expected_revision != current_revision:
                    raise DeploymentSettingConflictError(
                        "revision_conflict",
                        current_revision=current_revision,
                    )

                # Step 3: read current DB rows inside the locked transaction and run guard checks.
                _assert_not_env_locked()

                await cur.execute("SELECT name FROM deployment_settings ORDER BY name")
                existing_name_rows = await cur.fetchall()
                existing_names = {str(_col(r, 0, "name")) for r in (existing_name_rows or ())}
                existing_values, _failed = await _decrypt_rows_in_transaction(
                    conn, cur, sorted(existing_names)
                )

                # Build merged DB rows & candidate env snapshot for owner and cross-setting checks.
                merged_rows = dict(existing_values)
                for key, val in normalized.items():
                    if val is None:
                        merged_rows.pop(key, None)
                    else:
                        merged_rows[key] = val

                at_start = setup_env._snapshot()
                merged_env = _build_merged_env_for_validation(merged_rows, at_start)

                # Restoring colleague sharing to a default that is off also restores a saved
                # dispatch switch, as switching sharing off from the panel does. The implied
                # clear is exempt from the owner check below; an env-held dispatch keeps its row.
                implied_clears: set[str] = set()
                if (
                    DALTON_CAP_COLLEAGUE_SHARING_KEY in normalized
                    and normalized[DALTON_CAP_COLLEAGUE_SHARING_KEY] is None
                    and DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY not in normalized
                    and DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY in merged_rows
                    and not setup_env.set_outside_app(DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY)
                    and CapabilityId.COLLEAGUE_SHARING
                    not in effective_capabilities(profile=active_profile, environ=merged_env)
                ):
                    normalized[DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY] = None
                    implied_clears.add(DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY)
                    merged_rows.pop(DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY, None)
                    merged_env = _build_merged_env_for_validation(merged_rows, at_start)

                # Colleague dispatch prerequisite capability validation (§2.3):
                # Keeping DALTON_COLLEAGUE_DISPATCH_ENABLED active while COLLEAGUE_SHARING
                # is disabled (whether enabling dispatch or disabling sharing alone) returns
                # 422 prerequisite_capability_disabled.
                colleague_keys_touched = {
                    DALTON_CAP_COLLEAGUE_SHARING_KEY,
                    DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY,
                } & set(normalized.keys())
                if colleague_keys_touched:
                    raw_dispatch = merged_env.get(DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY)
                    if raw_dispatch is not None:
                        dispatch_on = parse_env_bool(raw_dispatch)
                    else:
                        from src.dalton.settings import get_profile_dalton_config

                        dispatch_on = get_profile_dalton_config(
                            active_profile
                        ).colleague_dispatch.enabled
                    if dispatch_on:
                        caps = effective_capabilities(
                            profile=active_profile, environ=merged_env
                        )
                        if CapabilityId.COLLEAGUE_SHARING not in caps:
                            raise DeploymentSettingValidationError(
                                [
                                    {
                                        "setting_name": DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY,
                                        "reason": "prerequisite_capability_disabled",
                                    }
                                ]
                            )

                # Channel sub-capability explicit enable parent-gateway prerequisite check (§2.3):
                if (
                    normalized.get(DALTON_CAP_CHANNEL_FEISHU_KEY) == "true"
                    or normalized.get(DALTON_CAP_CHANNEL_DISCORD_KEY) == "true"
                ):
                    caps = effective_capabilities(
                        profile=active_profile, environ=merged_env
                    )
                    if CapabilityId.CHANNEL_GATEWAY not in caps:
                        parent_cap_errors: list[dict[str, str]] = []
                        if normalized.get(DALTON_CAP_CHANNEL_FEISHU_KEY) == "true":
                            parent_cap_errors.append(
                                {
                                    "setting_name": DALTON_CAP_CHANNEL_FEISHU_KEY,
                                    "reason": "prerequisite_capability_disabled",
                                }
                            )
                        if normalized.get(DALTON_CAP_CHANNEL_DISCORD_KEY) == "true":
                            parent_cap_errors.append(
                                {
                                    "setting_name": DALTON_CAP_CHANNEL_DISCORD_KEY,
                                    "reason": "prerequisite_capability_disabled",
                                }
                            )
                        raise DeploymentSettingValidationError(parent_cap_errors)

                # Batch 4 transcription enable prerequisite check (§1.3 B6, §2.3, §5.4.1):
                # Enabling DALTON_CAP_TRANSCRIPTION="true" requires transcription object
                # storage and DALTON_TRANSCRIPTION_TOKEN to be configured in the environment.
                if normalized.get(DALTON_CAP_TRANSCRIPTION_KEY) == "true":
                    from src.dalton.settings import (
                        get_dalton_transcription_token,
                        is_local_transcription_ticket_secret_satisfied,
                    )
                    from src.dalton.transcription_storage import (
                        is_transcription_storage_configured,
                    )

                    if (
                        not is_transcription_storage_configured()
                        or not get_dalton_transcription_token()
                    ):
                        raise DeploymentSettingValidationError(
                            [
                                {
                                    "setting_name": DALTON_CAP_TRANSCRIPTION_KEY,
                                    "reason": "transcription_prerequisites_missing",
                                }
                            ]
                        )
                    if not is_local_transcription_ticket_secret_satisfied():
                        raise DeploymentSettingValidationError(
                            [
                                {
                                    "setting_name": DALTON_CAP_TRANSCRIPTION_KEY,
                                    "reason": "transcription_ticket_secret_missing",
                                }
                            ]
                        )

                # Unified owner-enablement check against merged draft env (§2.1):
                # Enforced for all active owner-filtered batches (Step 4d: Batches 1–4).
                # Allows enabling a capability switch and filling its subordinate credentials
                # in the same PUT request, as well as turning off/clearing a subordinate
                # boolean while disabling its owning capability in the same PUT; rejects
                # fields whose owner remains disabled (422 owner_disabled).
                pre_env = _build_merged_env_for_validation(existing_values, at_start)
                owner_errors: list[dict[str, str]] = []
                for name in normalized:
                    if name in implied_clears:
                        continue
                    spec = get_field_spec(
                        name, profile=active_profile, include_inactive_llm=True
                    )
                    if (
                        spec is not None
                        and is_owner_filter_active(spec, profile=active_profile)
                        and not is_field_owner_enabled(
                            spec.owner, merged_env, profile=active_profile
                        )
                    ):
                        disabling_active_subordinate_bool = (
                            spec.input_kind in ("boolean", "boolean_one")
                            and normalized[name] in (None, "false")
                            and is_field_owner_enabled(
                                spec.owner, pre_env, profile=active_profile
                            )
                        )
                        if not disabling_active_subordinate_bool:
                            owner_errors.append(
                                {
                                    "setting_name": name,
                                    "reason": "owner_disabled",
                                }
                            )
                if firecrawl_pool_ops is not None:
                    fc_spec = get_field_spec(FIRECRAWL_API_KEY, profile=active_profile)
                    if fc_spec is None or (
                        is_owner_filter_active(fc_spec, profile=active_profile)
                        and not is_field_owner_enabled(
                            fc_spec.owner, merged_env, profile=active_profile
                        )
                    ):
                        owner_errors.append(
                            {
                                "setting_name": FIRECRAWL_API_KEY,
                                "reason": "owner_disabled",
                            }
                        )
                if owner_errors:
                    raise DeploymentSettingValidationError(owner_errors)

                # Group completeness check for every touched pair_required=True group.
                touched_groups: set[str] = set()
                for name in normalized:
                    spec = get_field_spec(
                        name, profile=active_profile, include_inactive_llm=True
                    )
                    if spec is not None and spec.credential_group:
                        touched_groups.add(spec.credential_group)

                group_errors: list[dict[str, str]] = []
                for group_name in sorted(touched_groups):
                    group_spec = get_credential_group_spec(group_name)
                    if group_spec is None or not group_spec.pair_required:
                        continue
                    merged_present: list[str] = []
                    merged_missing: list[str] = []
                    for key in group_spec.keys:
                        eff = (
                            normalized[key]
                            if key in normalized
                            else existing_values.get(key)
                        )
                        if eff:
                            merged_present.append(key)
                        else:
                            merged_missing.append(key)
                    if merged_present and merged_missing:
                        for missing_key in merged_missing:
                            group_errors.append(
                                {
                                    "setting_name": missing_key,
                                    "reason": "incomplete_credential_group",
                                }
                            )
                if group_errors:
                    raise DeploymentSettingValidationError(group_errors)

                # Discord bot group: optional Application ID cannot be saved without a Bot Token (§2.3).
                if "discord_bot" in touched_groups:
                    eff_bot_token = (
                        normalized[DALTON_DISCORD_BOT_TOKEN_KEY]
                        if DALTON_DISCORD_BOT_TOKEN_KEY in normalized
                        else existing_values.get(DALTON_DISCORD_BOT_TOKEN_KEY)
                    )
                    eff_app_id = (
                        normalized[DALTON_DISCORD_APPLICATION_ID_KEY]
                        if DALTON_DISCORD_APPLICATION_ID_KEY in normalized
                        else existing_values.get(DALTON_DISCORD_APPLICATION_ID_KEY)
                    )
                    if eff_app_id and not eff_bot_token:
                        raise DeploymentSettingValidationError(
                            [
                                {
                                    "setting_name": DALTON_DISCORD_BOT_TOKEN_KEY,
                                    "reason": "incomplete_credential_group",
                                }
                            ]
                        )

                # Plugin marketplace cross-key rules (§2.3):
                # 1. Token without URL is forbidden.
                # 2. Changing URL when a token is already saved requires re-entering (or clearing)
                #    the token AND passing confirm_url_rebind=True.
                # 3. Merged URL + token must satisfy the shared URL/token rule (tokens are
                #    only valid for GitHub repository URLs, never other forges or direct archives).
                if "plugin_marketplace" in touched_groups:
                    old_url = existing_values.get(PLUGIN_MARKETPLACE_URL_KEY)
                    old_token = existing_values.get(PLUGIN_MARKETPLACE_TOKEN_KEY)
                    eff_url = (
                        normalized[PLUGIN_MARKETPLACE_URL_KEY]
                        if PLUGIN_MARKETPLACE_URL_KEY in normalized
                        else old_url
                    )
                    eff_token = (
                        normalized[PLUGIN_MARKETPLACE_TOKEN_KEY]
                        if PLUGIN_MARKETPLACE_TOKEN_KEY in normalized
                        else old_token
                    )
                    if eff_token and not eff_url:
                        raise DeploymentSettingValidationError(
                            [
                                {
                                    "setting_name": PLUGIN_MARKETPLACE_URL_KEY,
                                    "reason": "incomplete_credential_group",
                                }
                            ]
                        )
                    url_changed = (
                        PLUGIN_MARKETPLACE_URL_KEY in normalized
                        and normalized[PLUGIN_MARKETPLACE_URL_KEY] is not None
                        and normalized[PLUGIN_MARKETPLACE_URL_KEY] != old_url
                    )
                    if url_changed and old_token:
                        if PLUGIN_MARKETPLACE_TOKEN_KEY not in normalized or not confirm_url_rebind:
                            raise DeploymentSettingValidationError(
                                [
                                    {
                                        "setting_name": PLUGIN_MARKETPLACE_TOKEN_KEY,
                                        "reason": "token_reentry_required_on_url_change",
                                    }
                                ]
                            )
                    _, err_setting, err_reason = validate_marketplace_url_and_token(
                        eff_url, eff_token
                    )
                    if err_reason is not None and err_setting is not None:
                        raise DeploymentSettingValidationError(
                            [
                                {
                                    "setting_name": err_setting,
                                    "reason": err_reason,
                                }
                            ]
                        )

                # Cloud sandbox provider key completeness & existing-instance rotation confirmation (§2.3).
                sandbox_keys_touched = {
                    SANDBOX_PROVIDER_KEY,
                    DAYTONA_API_KEY,
                    E2B_API_KEY,
                } & set(normalized.keys())
                if sandbox_keys_touched:
                    from harness.config.file_utils import load_agent_config

                    agent_cfg = load_agent_config()
                    missing_cloud_errors = _missing_cloud_provider_key_errors(
                        merged_env, config_data=agent_cfg
                    )
                    if missing_cloud_errors:
                        raise DeploymentSettingValidationError(missing_cloud_errors)

                    cloud_key_mutated: list[tuple[str, str]] = []
                    for kind, key_name in _CLOUD_SANDBOX_KEY_BY_PROVIDER.items():
                        if key_name not in normalized:
                            continue
                        old_val = existing_values.get(key_name)
                        new_val = normalized[key_name]
                        if new_val != old_val:
                            cloud_key_mutated.append((kind, key_name))
                    if cloud_key_mutated and not confirm_cloud_key_rotation:
                        counts = await query_existing_cloud_computer_counts(cur)
                        for kind, key_name in cloud_key_mutated:
                            if counts.get(kind, 0) > 0:
                                raise DeploymentSettingConflictError(
                                    "cloud_computers_reconnect_at_risk",
                                    setting_name=key_name,
                                    affected_computers=counts[kind],
                                )

                # Channel sub-capability explicit enable credential readiness checks (§2.3, §5.3.1):
                # Writing DALTON_CAP_CHANNEL_FEISHU="true" or DALTON_CAP_CHANNEL_DISCORD="true"
                # requires ready feishu_app / discord_bot credentials (parent gateway already checked above).
                if (
                    normalized.get(DALTON_CAP_CHANNEL_FEISHU_KEY) == "true"
                    or normalized.get(DALTON_CAP_CHANNEL_DISCORD_KEY) == "true"
                ):
                    channel_cap_errors: list[dict[str, str]] = []

                    if normalized.get(DALTON_CAP_CHANNEL_FEISHU_KEY) == "true":
                        feishu_src = (
                            at_start
                            if locked_env_key_for_group("feishu_app", at_start) is not None
                            else merged_rows
                        )
                        feishu_ready, _ = _evaluate_group_from_mapping(
                            (FEISHU_APP_ID_KEY, FEISHU_APP_SECRET_KEY),
                            feishu_src,
                            pair_required=True,
                        )
                        if not feishu_ready:
                            channel_cap_errors.append(
                                {
                                    "setting_name": DALTON_CAP_CHANNEL_FEISHU_KEY,
                                    "reason": "channel_credentials_required",
                                }
                            )

                    if normalized.get(DALTON_CAP_CHANNEL_DISCORD_KEY) == "true":
                        discord_src = (
                            at_start
                            if locked_env_key_for_group("discord_bot", at_start) is not None
                            else merged_rows
                        )
                        discord_ready, _ = _evaluate_group_from_mapping(
                            (
                                DALTON_DISCORD_BOT_TOKEN_KEY,
                                DALTON_DISCORD_APPLICATION_ID_KEY,
                            ),
                            discord_src,
                            pair_required=False,
                            required_keys=(DALTON_DISCORD_BOT_TOKEN_KEY,),
                        )
                        if not discord_ready:
                            channel_cap_errors.append(
                                {
                                    "setting_name": DALTON_CAP_CHANNEL_DISCORD_KEY,
                                    "reason": "channel_credentials_required",
                                }
                            )

                    if channel_cap_errors:
                        raise DeploymentSettingValidationError(channel_cap_errors)

                # Batch 4 embedding cross-field validation (§2.3): validate merged config
                # (including Gemini task_type compatibility, Gemini + custom base URL refusal,
                # and locked vector-index metadata/dimension checks) without echoing raw values.
                if "embedding" in touched_groups:
                    from src.dalton.embeddings.config import (
                        EmbeddingConfigError,
                        resolve_embedding_base_url,
                        resolve_embedding_config,
                        validate_embedding_task_type,
                    )
                    from src.dalton.embeddings.metadata import (
                        EmbeddingDimensionMismatchError,
                        EmbeddingMetadataMismatchError,
                        get_embedding_metadata,
                        is_metadata_db_unavailable_error,
                        validate_embedding_metadata_match,
                    )

                    at_start = setup_env._snapshot()
                    existing_env = _build_merged_env_for_validation(existing_values, at_start)
                    merged_env = _build_merged_env_for_validation(merged_rows, at_start)
                    try:
                        eff_emb_cfg = resolve_embedding_config(
                            profile=active_profile, environ=merged_env
                        )
                    except EmbeddingConfigError:
                        emb_errors: list[dict[str, str]] = []
                        eff_prov = (
                            merged_env.get(DALTON_EMBEDDING_PROVIDER_KEY)
                            or ("gemini" if active_profile is DeploymentProfile.EVERFLOW else "openai")
                        ).strip().lower()
                        for tt_key in (
                            DALTON_EMBEDDING_TASK_TYPE_DOC_KEY,
                            DALTON_EMBEDDING_TASK_TYPE_QUERY_KEY,
                        ):
                            raw_tt = merged_env.get(tt_key)
                            if raw_tt:
                                try:
                                    validate_embedding_task_type(
                                        raw_tt, provider=eff_prov, source=tt_key
                                    )
                                except EmbeddingConfigError:
                                    emb_errors.append(
                                        {
                                            "setting_name": tt_key,
                                            "reason": "invalid_embedding_task_type",
                                        }
                                    )
                        if not emb_errors:
                            emb_errors.append(
                                {
                                    "setting_name": DALTON_EMBEDDING_PROVIDER_KEY,
                                    "reason": "invalid_embedding_config",
                                }
                            )
                        raise DeploymentSettingValidationError(emb_errors)

                    explicit_emb_base = str(
                        merged_env.get(DALTON_EMBEDDING_BASE_URL_KEY) or ""
                    ).strip()
                    if eff_emb_cfg.provider == "gemini" and explicit_emb_base:
                        raise DeploymentSettingValidationError(
                            [
                                {
                                    "setting_name": DALTON_EMBEDDING_PROVIDER_KEY,
                                    "reason": "gemini_custom_embedding_base_url_unsupported",
                                    "message": (
                                        "Custom DALTON_EMBEDDING_BASE_URL in .env is not supported "
                                        "with the Gemini embedding provider; keep "
                                        "DALTON_EMBEDDING_PROVIDER='openai' for OpenAI-compatible "
                                        "endpoints or clear DALTON_EMBEDDING_BASE_URL in .env."
                                    ),
                                }
                            ]
                        )

                    # Endpoint-change key guard: if the effective embedding endpoint changes
                    # (for example switching provider) while an embedding key already exists,
                    # require explicitly submitting a new DALTON_EMBEDDING_API_KEY or clearing
                    # it in the same request (and prevent silently carrying OPENAI_API_KEY to a
                    # different custom .env host).
                    try:
                        old_emb_cfg = resolve_embedding_config(
                            profile=active_profile, environ=existing_env
                        )
                        old_emb_provider = old_emb_cfg.provider
                    except EmbeddingConfigError:
                        old_emb_provider = eff_emb_cfg.provider
                    old_emb_endpoint = (
                        "gemini://default"
                        if old_emb_provider == "gemini"
                        else resolve_embedding_base_url("openai", environ=existing_env)
                    )
                    new_emb_endpoint = (
                        "gemini://default"
                        if eff_emb_cfg.provider == "gemini"
                        else resolve_embedding_base_url("openai", environ=merged_env)
                    )
                    emb_endpoint_changed = canonical_endpoint_for_compare(
                        old_emb_endpoint
                    ) != canonical_endpoint_for_compare(new_emb_endpoint)
                    old_emb_key = str(existing_values.get(DALTON_EMBEDDING_API_KEY) or "").strip()
                    eff_emb_key = str(merged_rows.get(DALTON_EMBEDDING_API_KEY) or "").strip()
                    if emb_endpoint_changed and old_emb_key and DALTON_EMBEDDING_API_KEY not in normalized:
                        raise DeploymentSettingValidationError(
                            [
                                {
                                    "setting_name": DALTON_EMBEDDING_API_KEY,
                                    "reason": "api_key_required_on_endpoint_change",
                                    "message": (
                                        "Changing the embedding endpoint while "
                                        "DALTON_EMBEDDING_API_KEY is configured requires "
                                        "explicitly submitting a new DALTON_EMBEDDING_API_KEY "
                                        "or clearing it in the same request."
                                    ),
                                }
                            ]
                        )
                    if (
                        eff_emb_cfg.provider == "openai"
                        and not eff_emb_key
                        and str(merged_env.get(OPENAI_API_KEY) or "").strip()
                    ):
                        openai_origin_base = resolve_embedding_base_url(
                            "openai",
                            environ=existing_env,
                            include_embedding_override=False,
                        )
                        if canonical_endpoint_for_compare(
                            new_emb_endpoint
                        ) != canonical_endpoint_for_compare(openai_origin_base):
                            raise DeploymentSettingValidationError(
                                [
                                    {
                                        "setting_name": DALTON_EMBEDDING_API_KEY,
                                        "reason": "api_key_required_on_endpoint_change",
                                        "message": (
                                            "Using a custom DALTON_EMBEDDING_BASE_URL while "
                                            "OPENAI_API_KEY is configured requires "
                                            "explicitly submitting a dedicated "
                                            "DALTON_EMBEDDING_API_KEY for the new endpoint."
                                        ),
                                    }
                                ]
                            )

                    locked_meta = None
                    try:
                        async with conn.transaction():
                            locked_meta = await get_embedding_metadata(conn=conn)
                    except Exception as exc:
                        if not is_metadata_db_unavailable_error(exc):
                            raise

                    if locked_meta is not None:
                        try:
                            validate_embedding_metadata_match(eff_emb_cfg, locked_meta)
                        except EmbeddingDimensionMismatchError:
                            raise DeploymentSettingValidationError(
                                [
                                    {
                                        "setting_name": DALTON_EMBEDDING_DIMENSIONS_KEY,
                                        "reason": "embedding_dimension_mismatch",
                                        "message": (
                                            f"Configured embedding dimensions "
                                            f"({eff_emb_cfg.dimensions}) do not match the "
                                            f"locked vector index ({locked_meta.dimensions}); "
                                            f"keep {locked_meta.dimensions} or reindex before "
                                            "changing dimensions."
                                        ),
                                    }
                                ]
                            )
                        except EmbeddingMetadataMismatchError:
                            mismatch_setting = DALTON_EMBEDDING_PROVIDER_KEY
                            if eff_emb_cfg.provider != locked_meta.provider:
                                mismatch_setting = DALTON_EMBEDDING_PROVIDER_KEY
                            elif eff_emb_cfg.model_label != locked_meta.model_label:
                                mismatch_setting = DALTON_EMBEDDING_MODEL_KEY
                            elif eff_emb_cfg.api_model_name != locked_meta.api_model_name:
                                mismatch_setting = DALTON_EMBEDDING_API_MODEL_KEY
                            elif eff_emb_cfg.task_type_doc != locked_meta.task_type_doc:
                                mismatch_setting = DALTON_EMBEDDING_TASK_TYPE_DOC_KEY
                            elif eff_emb_cfg.task_type_query != locked_meta.task_type_query:
                                mismatch_setting = DALTON_EMBEDDING_TASK_TYPE_QUERY_KEY
                            raise DeploymentSettingValidationError(
                                [
                                    {
                                        "setting_name": mismatch_setting,
                                        "reason": "embedding_metadata_mismatch",
                                        "message": (
                                            "Embedding configuration conflicts with the locked "
                                            f"vector index (provider={locked_meta.provider}, "
                                            f"model={locked_meta.model_label}, "
                                            f"dimensions={locked_meta.dimensions}); "
                                            "align with the locked index or reindex first."
                                        ),
                                    }
                                ]
                            )

                # Batch 4 Whisper ASR cross-field isolation rules (§2.3, §5.4.1, §7 #4):
                # DALTON_WHISPER_API_BASE_URL is managed in A-class .env (read via merged_env):
                # 1. allow_no_auth=true requires an explicit DALTON_WHISPER_API_BASE_URL in .env.
                # 2. Custom non-api.openai.com endpoint with allow_no_auth=false requires
                #    dedicated DALTON_WHISPER_API_KEY (never falls back to OPENAI_API_KEY).
                if "whisper_asr" in touched_groups:
                    eff_whisper_base = (
                        merged_env.get(DALTON_WHISPER_API_BASE_URL_KEY) or ""
                    ).strip()
                    eff_whisper_key = (
                        merged_rows.get(DALTON_WHISPER_API_KEY) or ""
                    ).strip()
                    eff_whisper_no_auth = (
                        merged_rows.get(DALTON_WHISPER_ALLOW_NO_AUTH_KEY) or ""
                    ).strip().lower() == "true"

                    if eff_whisper_no_auth and not eff_whisper_base:
                        raise DeploymentSettingValidationError(
                            [
                                {
                                    "setting_name": DALTON_WHISPER_ALLOW_NO_AUTH_KEY,
                                    "reason": "whisper_base_url_required_for_no_auth",
                                }
                            ]
                        )
                    if (
                        eff_whisper_base
                        and not is_official_openai_whisper_base_url(eff_whisper_base)
                        and not eff_whisper_no_auth
                        and not eff_whisper_key
                    ):
                        raise DeploymentSettingValidationError(
                            [
                                {
                                    "setting_name": DALTON_WHISPER_API_KEY,
                                    "reason": "whisper_api_key_required_for_custom_endpoint",
                                }
                            ]
                        )

                # Resolve Firecrawl key pool mutations inside the locked transaction (§2.3).
                pool_writes: list[tuple[str, str | None, bool]] = []
                if firecrawl_pool_ops is not None:
                    for op in firecrawl_pool_ops:
                        if "keep_slot" in op:
                            src_rev = op.get("source_revision")
                            if (
                                not isinstance(src_rev, int)
                                or isinstance(src_rev, bool)
                                or src_rev < 0
                            ):
                                raise DeploymentSettingValidationError(
                                    [
                                        {
                                            "setting_name": FIRECRAWL_API_KEY,
                                            "reason": "invalid_slot_reference",
                                        }
                                    ]
                                )
                            if src_rev != current_revision:
                                raise DeploymentSettingConflictError(
                                    "revision_conflict",
                                    setting_name=FIRECRAWL_API_KEY,
                                    current_revision=current_revision,
                                )
                    compacted = _resolve_firecrawl_pool_in_tx(
                        firecrawl_pool_ops, existing_values
                    )
                    for idx, val in enumerate(compacted, start=1):
                        pool_writes.append((firecrawl_slot_key(idx), val, True))
                    # Delete any existing pool slots strictly past len(compacted) (including >16 legacy rows).
                    keep_count = len(compacted)
                    for existing_key in sorted(existing_names):
                        slot = parse_firecrawl_slot(existing_key)
                        if slot is not None and slot > keep_count:
                            pool_writes.append((existing_key, None, True))

                # Step 4: apply substantive upserts and deletes, collecting audit rows.
                audit_entries: list[tuple[str, str, str, str | None]] = []

                async def _apply_row(name: str, new_val: str | None, is_secret: bool) -> None:
                    had_row = name in existing_names
                    old_val = existing_values.get(name)
                    if new_val is None:
                        if not had_row:
                            return
                        await cur.execute(
                            "DELETE FROM deployment_settings WHERE name = %s",
                            (name,),
                        )
                        changed_names.append(name)
                        audit_entries.append((name, "clear", "saved", None))
                    else:
                        if had_row and old_val == new_val:
                            return
                        await cur.execute(
                            """
                            INSERT INTO deployment_settings (name, value, updated_at)
                            VALUES (%s, pgp_sym_encrypt(%s, %s), NOW())
                            ON CONFLICT (name) DO UPDATE
                            SET value = EXCLUDED.value, updated_at = NOW()
                            """,
                            (name, new_val, enc_key),
                        )
                        changed_names.append(name)
                        action = "rotate" if had_row else "set"
                        prev_source = "saved" if had_row else "unset"
                        fingerprint = (
                            _secret_fingerprint(enc_key, new_val)
                            if is_secret
                            else new_val[:200]
                        )
                        audit_entries.append((name, action, prev_source, fingerprint))

                for name, new_val in normalized.items():
                    spec = get_field_spec(
                        name, profile=active_profile, include_inactive_llm=True
                    )
                    assert spec is not None
                    await _apply_row(name, new_val, spec.secret)

                for name, new_val, is_secret in pool_writes:
                    await _apply_row(name, new_val, is_secret)

                # Step 5: bump revision and append audit rows in the same transaction.
                if audit_entries:
                    new_revision = current_revision + 1
                    await cur.execute(
                        """
                        UPDATE dalton_deployment_settings_meta
                        SET revision = %s,
                            updated_at = NOW(),
                            updated_by = %s
                        WHERE singleton = TRUE
                        """,
                        (new_revision, actor_user_id),
                    )
                    for setting_name, action, prev_source, fingerprint in audit_entries:
                        await cur.execute(
                            """
                            INSERT INTO dalton_deployment_settings_audit (
                                revision,
                                actor_user_id,
                                setting_name,
                                action,
                                previous_source,
                                value_fingerprint,
                                client_ip
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s)
                            """,
                            (
                                new_revision,
                                actor_user_id,
                                setting_name,
                                action,
                                prev_source,
                                fingerprint,
                                client_ip,
                            ),
                        )
                else:
                    new_revision = current_revision

    # Step 6: post-commit local refresh + guaranteed cross-worker broadcast + worker aggregation.
    from src.server.services.setup_settings import apply as setup_apply

    local_refresh_failed = False
    warnings: list[str] = []
    if changed_names:
        from src.server.services.setup_settings import follow as setup_follow

        try:
            await setup_apply.refresh()
        except Exception as exc:
            local_refresh_failed = True
            warnings.append("local_refresh_deferred")
            logger.warning(
                "Local deployment settings refresh deferred after commit (%s)",
                type(exc).__name__,
            )
        else:
            mark_applied_revision(new_revision)
        finally:
            try:
                await setup_follow.publish_changed()
            except Exception as exc:
                logger.warning(
                    "Cross-worker deployment settings notification failed (%s)",
                    type(exc).__name__,
                )

    # Saving the Google client stays allowed; the admin is told when this deployment's
    # callback address cannot be registered with Google so member connects would fail.
    if any(
        name in changed_names and str(changes.get(name) or "").strip()
        for name in (GOOGLE_OAUTH_CLIENT_ID_KEY, GOOGLE_OAUTH_CLIENT_SECRET_KEY)
    ):
        eligible, _reason = google_redirect_uri_eligible(get_dalton_public_app_url())
        if not eligible:
            warnings.append("google_redirect_uri_ineligible")

    applied_revision, any_worker_unapplied = await aggregate_worker_applied_state(
        local_applied_revision=get_applied_revision(),
        local_unapplied=bool(local_refresh_failed or setup_apply._unapplied),
    )
    pending_apply = bool(
        local_refresh_failed
        or applied_revision < new_revision
        or any_worker_unapplied
    )

    return WriteResult(
        revision=new_revision,
        changed_names=tuple(changed_names),
        pending_apply=pending_apply,
        warnings=tuple(warnings),
    )
