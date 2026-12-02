"""Process-local immutable credential snapshot and authoritative group read contract (§2.3).

Every consumer (personal integrations, internal Feishu compatibility endpoint,
channel gateway runtime-credentials sync, report delivery, Discord verification,
FMP market data, Firecrawl key pool, plugin marketplace, APNs push, SEC identity)
reads deployment-level credentials through this module's authoritative read APIs
so source precedence (``env > saved > unset``) and single-revision consistency are
guaranteed in one place.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal
from urllib.parse import urlsplit

from src.dalton.deployment_credentials import catalog as dc_catalog
from src.dalton.deployment_credentials.catalog import (
    ANTHROPIC_API_URL_KEY,
    ANTHROPIC_BASE_URL_KEY,
    APNS_BUNDLE_IDS_KEY,
    APNS_KEY_ID_KEY,
    APNS_PRIVATE_KEY_KEY,
    APNS_PRIVATE_KEY_PATH_KEY,
    APNS_TEAM_ID_KEY,
    DALTON_CAP_TRANSCRIPTION_KEY,
    DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY,
    DALTON_DISCORD_APPLICATION_ID_KEY,
    DALTON_DISCORD_BOT_TOKEN_KEY,
    DALTON_DISCORD_ENABLED_KEY,
    DALTON_DISCORD_STATUS_FEEDBACK_ENABLED_KEY,
    DALTON_FEISHU_ENABLED_KEY,
    DALTON_FEISHU_STATUS_FEEDBACK_ENABLED_KEY,
    DALTON_STATUS_FEEDBACK_ENABLED_KEY,
    DALTON_TRANSCRIPTION_ENABLED_KEY,
    DALTON_WEIXIN_ENABLED_KEY,
    DALTON_WEIXIN_STATUS_FEEDBACK_ENABLED_KEY,
    FEISHU_APP_ID_KEY,
    FEISHU_APP_SECRET_KEY,
    FIRECRAWL_API_KEY,
    FMP_API_KEY,
    GEMINI_API_KEY,
    GOOGLE_API_KEY,
    MAX_FIRECRAWL_WEB_POOL_SIZE,
    OPENAI_API_BASE_KEY,
    OPENAI_BASE_URL_KEY,
    PLUGIN_MARKETPLACE_TOKEN_KEY,
    PLUGIN_MARKETPLACE_URL_KEY,
    SEC_IDENTITY_ENV_KEYS,
    SEC_USER_AGENT_KEY,
    WEB_BASE_URL_KEY,
    firecrawl_slot_key,
    get_credential_group_spec,
    get_field_specs,
    is_firecrawl_pool_key,
    parse_firecrawl_slot,
)
from src.dalton.deployment_credentials.redirect_uri import google_redirect_uri_eligible
from src.dalton.sec_identity import validate_sec_user_agent_header
from src.dalton.services.channel_vault_credentials import DEDICATED_FEISHU_VAULT_KEYS
from src.dalton.settings import (
    get_dalton_public_app_url,
    is_dalton_enabled,
    resolve_runtime_boolean_setting,
)
from src.server.services.setup_settings import environment as setup_env

logger = logging.getLogger(__name__)

CredentialSource = Literal["env", "saved", "unset"]

_EMPTY_MAPPING: Mapping[str, str] = MappingProxyType({})
_FEISHU_APP_KEYS: tuple[str, str] = (FEISHU_APP_ID_KEY, FEISHU_APP_SECRET_KEY)
_DISCORD_APPLICATION_ID_RE = re.compile(r"^[0-9]{5,22}$")


@dataclass(frozen=True)
class CredentialSnapshot:
    """Immutable worker-local view of saved deployment settings."""

    revision: int
    values: MappingProxyType[str, str]
    version: int = 0


@dataclass(frozen=True)
class CredentialGroupResult:
    """Authoritative read result returned by ``get_credential_group`` / ``resolve_credential_group``."""

    group: str
    source: CredentialSource
    revision: int
    ready: bool
    values: Mapping[str, str]


@dataclass(frozen=True)
class CredentialGroupResolution:
    """Unified single-source group resolution shared by snapshot, admin GET, and probes.

    Carries both validated ``values`` (empty when a paired/required group is incomplete)
    and alias-normalized ``raw_values`` (for admin GET field display and probe draft merging),
    plus ``locked_env_key`` identifying the startup env variable locking the group.
    """

    group: str
    source: CredentialSource
    locked_env_key: str | None
    revision: int
    ready: bool
    values: Mapping[str, str]
    raw_values: Mapping[str, str]


@dataclass(frozen=True)
class FirecrawlKeyPoolSnapshot:
    """Single-source ordered Firecrawl API key pool snapshot (§2.3)."""

    source: Literal["env", "saved", "unset"]
    revision: int
    keys: tuple[str, ...]
    slot_keys: tuple[str, ...]
    readonly: bool
    warning: str | None = None
    env_exceeds_web_limit: bool = False

    @property
    def slot_count(self) -> int:
        return len(self.keys)


@dataclass(frozen=True)
class MarketplaceCredentialSnapshot:
    """Revision-bound plugin marketplace URL + optional read-only token snapshot (§2.3, §2.4)."""

    revision: int
    url: str
    token: str


_INITIAL_SNAPSHOT = CredentialSnapshot(
    revision=0,
    values=MappingProxyType({}),
    version=0,
)

# Single module-level immutable reference replaced atomically after export(rows).
_active_snapshot: CredentialSnapshot = _INITIAL_SNAPSHOT
# Highest revision that completed boot load or refresh() without error in this worker.
_applied_revision: int = 0


def get_active_snapshot() -> CredentialSnapshot:
    """Return the worker's current immutable ``CredentialSnapshot``."""
    return _active_snapshot


def get_applied_revision() -> int:
    """Return the highest deployment settings revision fully applied in this worker."""
    return _applied_revision


def mark_applied_revision(revision: int) -> None:
    """Record that this worker has completely applied ``revision`` without error."""
    global _applied_revision
    rev = int(revision)
    if rev > _applied_revision:
        _applied_revision = rev


def set_active_snapshot(snapshot: CredentialSnapshot) -> None:
    """Atomically replace the worker's active snapshot via a single reference assignment."""
    global _active_snapshot
    if snapshot is not _INITIAL_SNAPSHOT and snapshot.version <= _active_snapshot.version:
        snapshot = CredentialSnapshot(
            revision=snapshot.revision,
            values=snapshot.values,
            version=_active_snapshot.version + 1,
        )
    _active_snapshot = snapshot


def build_snapshot(
    revision: int,
    rows: Mapping[str, str],
) -> CredentialSnapshot:
    """Construct an immutable ``CredentialSnapshot`` from read results."""
    return CredentialSnapshot(
        revision=int(revision),
        values=MappingProxyType(dict(rows)),
        version=_active_snapshot.version + 1,
    )


def reset_active_snapshot_for_test() -> None:
    """Reset the worker snapshot to its empty initial state (test helper)."""
    global _applied_revision
    set_active_snapshot(_INITIAL_SNAPSHOT)
    _applied_revision = 0


def _startup_env() -> Mapping[str, str]:
    """Return frozen startup env if initialized, else current ``os.environ`` without mutating ``_at_start``."""
    if setup_env._at_start is not None:
        return setup_env._at_start
    return os.environ


def _non_empty_trimmed(mapping: Mapping[str, str], key: str) -> str:
    raw = mapping.get(key)
    if not isinstance(raw, str):
        return ""
    return raw.strip()


def _validate_credential_value(raw: str | None) -> tuple[str | None, bool]:
    """Return ``(cleaned_value, is_invalid)`` for single-token credentials (no whitespace).

    Missing/blank returns ``(None, False)``. Values containing internal whitespace,
    NUL bytes, or non-printable characters return ``(None, True)``.
    """
    if not isinstance(raw, str):
        return None, False
    val = raw.strip()
    if not val:
        return None, False
    if any(ch.isspace() or ch == "\x00" for ch in val) or not val.isprintable():
        return None, True
    return val, False


def validate_discord_bot_token_value(raw: str | None) -> tuple[str | None, bool]:
    """Validate a raw Discord bot token (no ``Bot `` prefix, no whitespace or control chars)."""
    if not isinstance(raw, str):
        return None, False
    if raw.lstrip().lower().startswith("bot "):
        return None, True
    return _validate_credential_value(raw)


def validate_discord_application_id_value(raw: str | None) -> tuple[str | None, bool]:
    """Validate an optional Discord Application ID (5–22 digit Snowflake)."""
    if not isinstance(raw, str):
        return None, False
    val = raw.strip()
    if not val:
        return None, False
    if not _DISCORD_APPLICATION_ID_RE.fullmatch(val):
        return None, True
    return val, False


def _validate_group_member_value(key: str, raw: str | None) -> tuple[str | None, bool]:
    """Key-aware value validation supporting multiline PEM, space-bearing headers, and Discord rules."""
    if not isinstance(raw, str):
        return None, False
    if key == APNS_PRIVATE_KEY_KEY:
        normalized = raw.replace("\\n", "\n").strip()
        if not normalized:
            return None, False
        if "\x00" in normalized or any(
            (not ch.isprintable() and ch not in ("\n", "\r", "\t")) for ch in normalized
        ):
            return None, True
        return normalized, False
    if key == SEC_USER_AGENT_KEY:
        cleaned, header_err = validate_sec_user_agent_header(raw)
        if header_err is not None:
            return None, True
        return cleaned, False
    if key in (APNS_BUNDLE_IDS_KEY, APNS_PRIVATE_KEY_PATH_KEY):
        val = raw.strip()
        if not val:
            return None, False
        if "\x00" in val or not val.isprintable():
            return None, True
        return val, False
    if key == DALTON_DISCORD_BOT_TOKEN_KEY:
        return validate_discord_bot_token_value(raw)
    if key == DALTON_DISCORD_APPLICATION_ID_KEY:
        return validate_discord_application_id_value(raw)
    return _validate_credential_value(raw)


def _evaluate_group_from_mapping(
    keys: tuple[str, ...],
    mapping: Mapping[str, str],
    *,
    pair_required: bool,
    required_keys: tuple[str, ...] = (),
) -> tuple[bool, Mapping[str, str]]:
    """Evaluate group readiness and resolved values strictly from one mapping."""
    resolved: dict[str, str] = {}
    missing: list[str] = []
    invalid: list[str] = []

    for key in keys:
        cleaned, is_invalid = _validate_group_member_value(key, mapping.get(key))
        if is_invalid:
            invalid.append(key)
        elif cleaned is None:
            missing.append(key)
        else:
            resolved[key] = cleaned

    if pair_required:
        if invalid or missing:
            return False, _EMPTY_MAPPING
        return True, MappingProxyType(resolved)
    if required_keys:
        if invalid or any(req not in resolved for req in required_keys):
            return False, _EMPTY_MAPPING
        return True, MappingProxyType(resolved)
    if not resolved:
        return False, _EMPTY_MAPPING
    return True, MappingProxyType(resolved)


def locked_env_key_for_group(
    group_name: str,
    at_start: Mapping[str, str] | None = None,
) -> str | None:
    """Return the first non-empty (after strip) startup env key locking ``group_name``."""
    env_map = setup_env._snapshot() if at_start is None else at_start
    if group_name == "firecrawl_keys":
        matched_slots: list[tuple[int, str]] = []
        for k, v in env_map.items():
            slot = parse_firecrawl_slot(k)
            if slot is not None and isinstance(v, str) and v.strip():
                matched_slots.append((slot, k))
        if not matched_slots:
            return None
        matched_slots.sort(key=lambda item: item[0])
        return matched_slots[0][1]

    spec = get_credential_group_spec(group_name)
    if spec is None:
        return None
    if group_name == "sec_identity":
        for key in spec.lock_keys:
            cleaned, header_err = validate_sec_user_agent_header(env_map.get(key))
            if cleaned is not None or header_err is not None:
                return key
        return None
    for key in spec.lock_keys:
        if _non_empty_trimmed(env_map, key):
            return key
    return None


def _evaluate_sec_identity_from_env(
    at_start: Mapping[str, str],
) -> tuple[bool, Mapping[str, str]]:
    """Resolve ``SEC_USER_AGENT`` from the 4-key compatibility chain in ``at_start``."""
    for key in SEC_IDENTITY_ENV_KEYS:
        cleaned, is_invalid = _validate_group_member_value(SEC_USER_AGENT_KEY, at_start.get(key))
        if is_invalid:
            return False, _EMPTY_MAPPING
        if cleaned is not None:
            return True, MappingProxyType({SEC_USER_AGENT_KEY: cleaned})
    return False, _EMPTY_MAPPING


def _evaluate_apns_from_env(
    at_start: Mapping[str, str],
) -> tuple[bool, Mapping[str, str]]:
    """Evaluate APNs from ``at_start``, accepting ``APNS_PRIVATE_KEY_PATH`` in place of inline PEM."""
    resolved: dict[str, str] = {}
    for key in (APNS_KEY_ID_KEY, APNS_TEAM_ID_KEY, APNS_BUNDLE_IDS_KEY):
        cleaned, is_invalid = _validate_group_member_value(key, at_start.get(key))
        if is_invalid or cleaned is None:
            return False, _EMPTY_MAPPING
        resolved[key] = cleaned

    pem_val, pem_invalid = _validate_group_member_value(
        APNS_PRIVATE_KEY_KEY, at_start.get(APNS_PRIVATE_KEY_KEY)
    )
    path_val, path_invalid = _validate_group_member_value(
        APNS_PRIVATE_KEY_PATH_KEY, at_start.get(APNS_PRIVATE_KEY_PATH_KEY)
    )
    if pem_invalid or path_invalid:
        return False, _EMPTY_MAPPING
    if pem_val:
        resolved[APNS_PRIVATE_KEY_KEY] = pem_val
    if path_val:
        resolved[APNS_PRIVATE_KEY_PATH_KEY] = path_val
    if not pem_val and not path_val:
        return False, _EMPTY_MAPPING
    return True, MappingProxyType(resolved)


def resolve_firecrawl_key_pool(
    *,
    environ_override: Mapping[str, str] | None = None,
    saved_rows_override: Mapping[str, str] | None = None,
    revision_override: int | None = None,
) -> FirecrawlKeyPoolSnapshot:
    """Resolve the single-source ordered Firecrawl API key pool (§2.3)."""
    snap = get_active_snapshot()
    revision = snap.revision if revision_override is None else int(revision_override)

    if environ_override is not None:
        env_map: Mapping[str, str] = environ_override
        booted = True
    elif is_dalton_enabled() and setup_env._at_start is not None:
        env_map = setup_env._at_start
        booted = True
    else:
        env_map = os.environ
        booted = False

    has_non_empty_env = False
    for key, val in env_map.items():
        if is_firecrawl_pool_key(key) and isinstance(val, str) and val.strip():
            has_non_empty_env = True
            break

    if has_non_empty_env:
        first = _non_empty_trimmed(env_map, FIRECRAWL_API_KEY)
        if not first:
            return FirecrawlKeyPoolSnapshot(
                source="env",
                revision=revision,
                keys=(),
                slot_keys=(),
                readonly=True,
                warning="env_backup_without_primary",
                env_exceeds_web_limit=False,
            )
        dedup_keys: list[str] = []
        dedup_slot_keys: list[str] = []
        seen_vals: set[str] = set()
        idx = 1
        while True:
            slot_name = firecrawl_slot_key(idx)
            val = _non_empty_trimmed(env_map, slot_name)
            if not val:
                break
            if val not in seen_vals:
                seen_vals.add(val)
                dedup_keys.append(val)
                dedup_slot_keys.append(slot_name)
            idx += 1
        return FirecrawlKeyPoolSnapshot(
            source="env",
            revision=revision,
            keys=tuple(dedup_keys),
            slot_keys=tuple(dedup_slot_keys),
            readonly=True,
            warning=None,
            env_exceeds_web_limit=len(dedup_keys) > MAX_FIRECRAWL_WEB_POOL_SIZE,
        )

    if not booted and saved_rows_override is None:
        return FirecrawlKeyPoolSnapshot(
            source="unset",
            revision=revision,
            keys=(),
            slot_keys=(),
            readonly=False,
            warning=None,
            env_exceeds_web_limit=False,
        )

    if saved_rows_override is not None:
        saved_map = saved_rows_override
    elif dc_catalog.DEFAULT_MAX_BATCH >= 2:
        saved_map = snap.values
    else:
        saved_map = _EMPTY_MAPPING

    dedup_keys = []
    dedup_slot_keys = []
    seen_vals = set()
    for idx in range(1, MAX_FIRECRAWL_WEB_POOL_SIZE + 1):
        slot_name = firecrawl_slot_key(idx)
        val = _non_empty_trimmed(saved_map, slot_name)
        if not val:
            break
        if val not in seen_vals:
            seen_vals.add(val)
            dedup_keys.append(val)
            dedup_slot_keys.append(slot_name)

    if dedup_keys:
        return FirecrawlKeyPoolSnapshot(
            source="saved",
            revision=revision,
            keys=tuple(dedup_keys),
            slot_keys=tuple(dedup_slot_keys),
            readonly=False,
            warning=None,
            env_exceeds_web_limit=False,
        )
    return FirecrawlKeyPoolSnapshot(
        source="unset",
        revision=revision,
        keys=(),
        slot_keys=(),
        readonly=False,
        warning=None,
        env_exceeds_web_limit=False,
    )


def inspect_feishu_app_incomplete(source: Literal["env", "saved"]) -> tuple[str, str, list[str]]:
    """Return ``(error_code, message, missing_or_invalid_keys)`` when env/saved feishu_app is not ready."""
    mapping = _startup_env() if source == "env" else get_active_snapshot().values
    missing: list[str] = []
    invalid: list[str] = []
    for key in _FEISHU_APP_KEYS:
        cleaned, is_invalid = _validate_credential_value(mapping.get(key))
        if is_invalid:
            invalid.append(key)
        elif cleaned is None:
            missing.append(key)
    if missing:
        return (
            f"{source}_credentials_missing",
            f"Dedicated Feishu {source} credentials missing or empty: {', '.join(missing)}",
            missing,
        )
    if invalid:
        return (
            f"{source}_credentials_invalid",
            f"Dedicated Feishu {source} credentials have invalid format: {', '.join(invalid)}",
            invalid,
        )
    return (
        f"{source}_credentials_missing",
        f"Dedicated Feishu {source} credentials are not configured.",
        list(_FEISHU_APP_KEYS),
    )


def read_group_raw_values_from_env(
    group_name: str,
    at_start: Mapping[str, str],
) -> dict[str, str]:
    """Read trimmed startup-env values for ``group_name``, normalizing all compatibility aliases.

    Precedence matches runtime SDKs, ``src/llms/endpoints.py``, and ``src/dalton/capabilities.py``:
    - ``sec_identity``: 4-key SEC compatibility chain
    - ``openai_llm``: ``OPENAI_API_BASE`` overrides ``OPENAI_BASE_URL``
    - ``anthropic_llm``: ``ANTHROPIC_API_URL`` overrides ``ANTHROPIC_BASE_URL``
    - ``gemini_llm``: ``GEMINI_API_KEY`` overrides ``GOOGLE_API_KEY``
    - ``transcription``: ``DALTON_CAP_TRANSCRIPTION`` overrides ``DALTON_TRANSCRIPTION_ENABLED``
    """
    spec = get_credential_group_spec(group_name)
    if spec is None:
        return {}
    if group_name == "sec_identity":
        _ready, sec_vals = _evaluate_sec_identity_from_env(at_start)
        return dict(sec_vals)

    raw_vals: dict[str, str] = {}
    for key in spec.keys:
        val = _non_empty_trimmed(at_start, key)
        if val:
            raw_vals[key] = val

    if group_name == "openai_llm":
        api_base = _non_empty_trimmed(at_start, OPENAI_API_BASE_KEY)
        if api_base:
            raw_vals[OPENAI_BASE_URL_KEY] = api_base
    elif group_name == "anthropic_llm":
        api_url = _non_empty_trimmed(at_start, ANTHROPIC_API_URL_KEY)
        if api_url:
            raw_vals[ANTHROPIC_BASE_URL_KEY] = api_url
    elif group_name == "gemini_llm" and GEMINI_API_KEY not in raw_vals:
        google_key = _non_empty_trimmed(at_start, GOOGLE_API_KEY)
        if google_key:
            raw_vals[GEMINI_API_KEY] = google_key
    elif group_name == "transcription" and DALTON_CAP_TRANSCRIPTION_KEY not in raw_vals:
        legacy_tx = _non_empty_trimmed(at_start, DALTON_TRANSCRIPTION_ENABLED_KEY)
        if legacy_tx:
            raw_vals[DALTON_CAP_TRANSCRIPTION_KEY] = legacy_tx

    return raw_vals


def resolve_credential_group_state(
    group_name: str,
    *,
    at_start: Mapping[str, str],
    saved_rows: Mapping[str, str],
    revision: int = 0,
    honor_batch_gate: bool = True,
) -> CredentialGroupResolution:
    """Resolve one credential group from ``at_start`` and ``saved_rows`` using ``env > saved > unset``.

    Single source of truth for alias normalization, env-lock detection, and source precedence
    shared by ``get_credential_group``, the admin GET router, and credential probes.
    """
    spec = get_credential_group_spec(group_name)
    if spec is None:
        raise ValueError(f"Unknown credential group: {group_name!r}")

    required_keys: tuple[str, ...] = (
        (DALTON_DISCORD_BOT_TOKEN_KEY,) if group_name == "discord_bot" else ()
    )
    locked_key = locked_env_key_for_group(group_name, at_start)
    if locked_key is not None:
        raw_env = read_group_raw_values_from_env(group_name, at_start)
        if group_name == "sec_identity":
            ready, values = _evaluate_sec_identity_from_env(at_start)
        elif group_name == "apns":
            ready, values = _evaluate_apns_from_env(at_start)
        else:
            ready, values = _evaluate_group_from_mapping(
                spec.keys,
                raw_env,
                pair_required=spec.pair_required,
                required_keys=required_keys,
            )
        return CredentialGroupResolution(
            group=group_name,
            source="env",
            locked_env_key=locked_key,
            revision=revision,
            ready=ready,
            values=values,
            raw_values=MappingProxyType(raw_env),
        )

    batch_allowed = (not honor_batch_gate) or (spec.batch <= dc_catalog.DEFAULT_MAX_BATCH)
    if batch_allowed and any(key in saved_rows for key in spec.keys):
        raw_saved = {key: saved_rows[key] for key in spec.keys if key in saved_rows}
        ready, values = _evaluate_group_from_mapping(
            spec.keys,
            raw_saved,
            pair_required=spec.pair_required,
            required_keys=required_keys,
        )
        return CredentialGroupResolution(
            group=group_name,
            source="saved",
            locked_env_key=None,
            revision=revision,
            ready=ready,
            values=values,
            raw_values=MappingProxyType(raw_saved),
        )

    return CredentialGroupResolution(
        group=group_name,
        source="unset",
        locked_env_key=None,
        revision=revision,
        ready=False,
        values=_EMPTY_MAPPING,
        raw_values=_EMPTY_MAPPING,
    )


def resolve_deployment_llm_base_url(
    provider_slug: str,
    *,
    manifest_base_url: str | None = None,
    base_url_override: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve the effective base URL for a deployment-level LLM provider (client & probe).

    Shared single source of truth between deployment fallback client construction
    (``src/server/services/llm/clients.py`` / ``src/llms/llm.py``) and credential probes
    (``src/dalton/deployment_credentials/probes.py``) so custom ``OPENAI_BASE_URL`` /
    ``OPENAI_API_BASE`` and ``ANTHROPIC_BASE_URL`` / ``ANTHROPIC_API_URL`` overrides
    are honored consistently and never send proxy-only keys to the manifest's official host.
    """
    explicit = str(base_url_override or "").strip()
    if explicit:
        return explicit

    slug = str(provider_slug or "").strip().lower()
    env_override = ""
    if slug == "openai":
        if environ is not None:
            env_override = (
                _non_empty_trimmed(environ, OPENAI_API_BASE_KEY)
                or _non_empty_trimmed(environ, OPENAI_BASE_URL_KEY)
            )
        else:
            env_override = (
                _non_empty_trimmed(os.environ, OPENAI_API_BASE_KEY)
                or _non_empty_trimmed(os.environ, OPENAI_BASE_URL_KEY)
            )
            if not env_override and is_dalton_enabled() and setup_env._at_start is not None:
                env_override = get_credential_group("openai_llm").values.get(
                    OPENAI_BASE_URL_KEY, ""
                )
    elif slug == "anthropic":
        if environ is not None:
            env_override = (
                _non_empty_trimmed(environ, ANTHROPIC_API_URL_KEY)
                or _non_empty_trimmed(environ, ANTHROPIC_BASE_URL_KEY)
            )
        else:
            env_override = (
                _non_empty_trimmed(os.environ, ANTHROPIC_API_URL_KEY)
                or _non_empty_trimmed(os.environ, ANTHROPIC_BASE_URL_KEY)
            )
            if not env_override and is_dalton_enabled() and setup_env._at_start is not None:
                env_override = get_credential_group("anthropic_llm").values.get(
                    ANTHROPIC_BASE_URL_KEY, ""
                )

    if env_override:
        return env_override
    manifest_clean = str(manifest_base_url or "").strip()
    return manifest_clean or None


def _evaluate_non_vault_source(
    group_name: str,
    keys: tuple[str, ...],
    *,
    pair_required: bool,
    snap: CredentialSnapshot,
    at_start: Mapping[str, str],
    lock_keys: tuple[str, ...] | None = None,
    group_batch: int = 1,
) -> CredentialGroupResult | None:
    """Resolve ``env`` or ``saved`` source for a group; return ``None`` when neither owns it."""
    _ = (keys, pair_required, lock_keys, group_batch)
    resolved = resolve_credential_group_state(
        group_name,
        at_start=at_start,
        saved_rows=snap.values,
        revision=snap.revision,
        honor_batch_gate=True,
    )
    if resolved.source == "unset":
        return None
    return CredentialGroupResult(
        group=resolved.group,
        source=resolved.source,
        revision=resolved.revision,
        ready=resolved.ready,
        values=resolved.values,
    )


def get_credential_group(group_name: str) -> CredentialGroupResult:
    """Synchronously read one credential group from the active worker snapshot.

    Enforces single-source precedence per group: ``env > saved > unset``.
    Half-configured paired ``env`` or ``saved`` groups lock to that source with ``ready=False``
    and empty ``values`` rather than falling back to lower-priority sources.
    """
    spec = get_credential_group_spec(group_name)
    if spec is None:
        raise ValueError(f"Unknown credential group: {group_name!r}")

    if group_name == "firecrawl_keys":
        pool = resolve_firecrawl_key_pool()
        return CredentialGroupResult(
            group="firecrawl_keys",
            source=pool.source,
            revision=pool.revision,
            ready=bool(pool.keys),
            values=MappingProxyType(dict(zip(pool.slot_keys, pool.keys))),
        )

    snap = get_active_snapshot()
    at_start = _startup_env()

    resolved = _evaluate_non_vault_source(
        group_name,
        spec.keys,
        pair_required=spec.pair_required,
        snap=snap,
        at_start=at_start,
        lock_keys=spec.lock_keys,
        group_batch=spec.batch,
    )
    if resolved is not None:
        return resolved

    return CredentialGroupResult(
        group=group_name,
        source="unset",
        revision=snap.revision,
        ready=False,
        values=_EMPTY_MAPPING,
    )


async def resolve_credential_group(group_name: str) -> CredentialGroupResult:
    """Asynchronously resolve one credential group using ``env > saved > unset`` precedence."""
    return get_credential_group(group_name)


async def resolve_feishu_app_credentials() -> CredentialGroupResult:
    """Resolve the ``feishu_app`` credential group from the active deployment snapshot."""
    return await resolve_credential_group("feishu_app")


def get_feishu_event_credentials() -> CredentialGroupResult:
    """Synchronously read the ``feishu_event`` credential group from the active snapshot."""
    return get_credential_group("feishu_event")


def get_marketplace_credentials() -> MarketplaceCredentialSnapshot:
    """Return one revision-bound ``(revision, url, token)`` snapshot for the plugin marketplace."""
    if is_dalton_enabled() and setup_env._at_start is not None:
        res = get_credential_group("plugin_marketplace")
        return MarketplaceCredentialSnapshot(
            revision=res.revision,
            url=res.values.get(PLUGIN_MARKETPLACE_URL_KEY, ""),
            token=res.values.get(PLUGIN_MARKETPLACE_TOKEN_KEY, ""),
        )
    return MarketplaceCredentialSnapshot(
        revision=0,
        url=os.getenv(PLUGIN_MARKETPLACE_URL_KEY, "").strip(),
        token=os.getenv(PLUGIN_MARKETPLACE_TOKEN_KEY, "").strip(),
    )


def marketplace_url_host(url: str) -> str:
    """Return only the hostname of ``url`` for safe operational logging (never path/query/fragment)."""
    if not isinstance(url, str):
        return "unknown"
    try:
        host = urlsplit(url.strip()).hostname
    except ValueError:
        return "unknown"
    return host or "unknown"


def marketplace_url_fingerprint(url: str) -> str:
    """Return a 16-hex-character SHA-256 fingerprint of ``url`` for safe cache keys and logs."""
    if not isinstance(url, str):
        return "0" * 16
    return hashlib.sha256(url.strip().encode("utf-8")).hexdigest()[:16]


def resolve_fmp_api_key() -> str:
    """Return the active ``FMP_API_KEY`` from the Dalton snapshot when enabled, or ``os.environ`` otherwise."""
    if is_dalton_enabled() and setup_env._at_start is not None:
        res = get_credential_group("fmp")
        return res.values.get(FMP_API_KEY, "")
    return os.getenv(FMP_API_KEY, "").strip()


def google_oauth_ready() -> bool:
    """Return True when ``google_oauth`` credentials are complete and the redirect URI is eligible."""
    if not get_credential_group("google_oauth").ready:
        return False
    eligible, _reason = google_redirect_uri_eligible(get_dalton_public_app_url())
    return eligible


def feishu_app_ready() -> bool:
    """Return True when ``feishu_app`` credentials are complete in the active snapshot."""
    return get_credential_group("feishu_app").ready


def _resolve_snapshot_scalar(
    name: str,
    *,
    batch: int,
    snap: CredentialSnapshot,
    at_start: Mapping[str, str],
) -> str | None:
    env_val = _non_empty_trimmed(at_start, name)
    if env_val:
        return env_val
    if batch <= dc_catalog.DEFAULT_MAX_BATCH and name in snap.values:
        return snap.values[name].strip()
    return None


def _resolve_snapshot_bool(
    name: str,
    *,
    default: bool,
    batch: int,
    snap: CredentialSnapshot,
    at_start: Mapping[str, str],
) -> bool:
    raw = _resolve_snapshot_scalar(name, batch=batch, snap=snap, at_start=at_start)
    if raw is None or raw == "":
        return default
    return raw.lower() in ("1", "true", "yes", "on")


def build_channel_gateway_runtime_credentials() -> dict[str, Any]:
    """Assemble the startup runtime-credentials payload for ``dalton-channel-gateway`` (§5.3.1).

    Reads exclusively from the active worker snapshot + startup env (honoring
    ``DEFAULT_MAX_BATCH`` and ``env > saved > unset`` precedence). Credential
    fields return empty strings when a group is unconfigured or its channel
    capability is disabled.
    """
    from src.dalton.capabilities import CapabilityId, effective_capabilities

    snap = get_active_snapshot()
    at_start = _startup_env()

    eff_env: dict[str, str] = dict(os.environ)
    for spec in get_field_specs(max_batch=dc_catalog.DEFAULT_MAX_BATCH):
        env_raw = _non_empty_trimmed(at_start, spec.name)
        if env_raw:
            eff_env[spec.name] = env_raw
        elif spec.name in snap.values:
            eff_env[spec.name] = snap.values[spec.name]

    caps = effective_capabilities(environ=eff_env)

    web_base_raw = (
        _resolve_snapshot_scalar(WEB_BASE_URL_KEY, batch=3, snap=snap, at_start=at_start)
        or get_dalton_public_app_url()
        or ""
    )
    web_base_url = web_base_raw.strip().rstrip("/")

    colleague_dispatch_enabled = resolve_runtime_boolean_setting(
        DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY,
        environ=eff_env,
    )

    status_feedback = {
        "enabled": _resolve_snapshot_bool(
            DALTON_STATUS_FEEDBACK_ENABLED_KEY,
            default=True,
            batch=3,
            snap=snap,
            at_start=at_start,
        ),
        "platforms": {
            "feishu": _resolve_snapshot_bool(
                DALTON_FEISHU_STATUS_FEEDBACK_ENABLED_KEY,
                default=True,
                batch=3,
                snap=snap,
                at_start=at_start,
            ),
            "discord": _resolve_snapshot_bool(
                DALTON_DISCORD_STATUS_FEEDBACK_ENABLED_KEY,
                default=True,
                batch=3,
                snap=snap,
                at_start=at_start,
            ),
            "weixin": _resolve_snapshot_bool(
                DALTON_WEIXIN_STATUS_FEEDBACK_ENABLED_KEY,
                default=True,
                batch=3,
                snap=snap,
                at_start=at_start,
            ),
        },
    }

    feishu_cap = CapabilityId.CHANNEL_FEISHU in caps
    feishu_group = get_credential_group("feishu_app")
    feishu_ready = bool(feishu_cap and feishu_group.ready)
    feishu_payload = {
        "enabled": bool(
            feishu_cap
            and _resolve_snapshot_bool(
                DALTON_FEISHU_ENABLED_KEY,
                default=False,
                batch=3,
                snap=snap,
                at_start=at_start,
            )
        ),
        "app_id": feishu_group.values.get(FEISHU_APP_ID_KEY, "") if feishu_ready else "",
        "app_secret": (
            feishu_group.values.get(FEISHU_APP_SECRET_KEY, "") if feishu_ready else ""
        ),
    }

    discord_cap = CapabilityId.CHANNEL_DISCORD in caps
    discord_group = get_credential_group("discord_bot")
    discord_ready = bool(discord_cap and discord_group.ready)
    discord_payload = {
        "enabled": bool(
            discord_cap
            and _resolve_snapshot_bool(
                DALTON_DISCORD_ENABLED_KEY,
                default=False,
                batch=3,
                snap=snap,
                at_start=at_start,
            )
        ),
        "bot_token": (
            discord_group.values.get(DALTON_DISCORD_BOT_TOKEN_KEY, "")
            if discord_ready
            else ""
        ),
        "application_id": (
            discord_group.values.get(DALTON_DISCORD_APPLICATION_ID_KEY, "")
            if discord_ready
            else ""
        ),
    }

    weixin_cap = CapabilityId.CHANNEL_WEIXIN in caps
    weixin_payload = {
        "enabled": bool(
            weixin_cap
            and _resolve_snapshot_bool(
                DALTON_WEIXIN_ENABLED_KEY,
                default=False,
                batch=3,
                snap=snap,
                at_start=at_start,
            )
        ),
    }

    return {
        "revision": snap.revision,
        "web_base_url": web_base_url,
        "colleague_dispatch_enabled": colleague_dispatch_enabled,
        "status_feedback": status_feedback,
        "feishu": feishu_payload,
        "discord": discord_payload,
        "weixin": weixin_payload,
    }


def active_deployment_secret_values() -> tuple[tuple[str, str], ...]:
    """Return ``(env_name, value)`` pairs for active pure-backend deployment secrets (for redaction).

    Includes process environment, startup snapshot (if initialized), active saved
    snapshot rows, and dynamic ``FIRECRAWL_API_KEY_k`` slots (including ``k > 16``).
    Deliberately excludes ``FMP_API_KEY`` per §2.3 / §3.2.
    """
    from src.dalton.deployment_credentials.catalog import DEPLOYMENT_SECRET_ENV_NAMES

    snap = get_active_snapshot()
    at_start = setup_env._at_start or _EMPTY_MAPPING

    names: list[str] = list(DEPLOYMENT_SECRET_ENV_NAMES)
    seen_names: set[str] = set(names)
    for mapping in (os.environ, at_start, snap.values):
        for key in mapping:
            if is_firecrawl_pool_key(key) and key not in seen_names:
                seen_names.add(key)
                names.append(key)

    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for name in names:
        sources = (
            os.environ.get(name),
            at_start.get(name),
            snap.values.get(name),
        )
        for raw in sources:
            if not isinstance(raw, str):
                continue
            cleaned = raw.strip()
            if cleaned and (name, cleaned) not in seen:
                seen.add((name, cleaned))
                pairs.append((name, cleaned))
    return tuple(pairs)


def redact_deployment_secrets(text: str) -> str:
    """Replace active deployment secrets meeting ``MIN_REDACT_SECRET_LEN`` with ``[REDACTED:NAME]``."""
    from src.server.utils.secret_redactor import MIN_REDACT_SECRET_LEN

    for name, value in sorted(
        active_deployment_secret_values(), key=lambda kv: len(kv[1]), reverse=True
    ):
        if value and len(value) >= MIN_REDACT_SECRET_LEN and value in text:
            text = text.replace(value, f"[REDACTED:{name}]")
    return text


__all__ = [
    "CredentialGroupResolution",
    "CredentialGroupResult",
    "CredentialSnapshot",
    "CredentialSource",
    "DEDICATED_FEISHU_VAULT_KEYS",
    "FirecrawlKeyPoolSnapshot",
    "MarketplaceCredentialSnapshot",
    "active_deployment_secret_values",
    "build_channel_gateway_runtime_credentials",
    "build_snapshot",
    "feishu_app_ready",
    "get_active_snapshot",
    "get_credential_group",
    "get_feishu_event_credentials",
    "get_marketplace_credentials",
    "google_oauth_ready",
    "inspect_feishu_app_incomplete",
    "locked_env_key_for_group",
    "marketplace_url_host",
    "read_group_raw_values_from_env",
    "redact_deployment_secrets",
    "reset_active_snapshot_for_test",
    "resolve_credential_group",
    "resolve_credential_group_state",
    "resolve_deployment_llm_base_url",
    "resolve_feishu_app_credentials",
    "resolve_firecrawl_key_pool",
    "resolve_fmp_api_key",
    "set_active_snapshot",
    "validate_discord_application_id_value",
    "validate_discord_bot_token_value",
]
