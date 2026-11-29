"""Process-local immutable credential snapshot and authoritative group read contract (§2.3).

Every consumer (personal integrations, internal Feishu compatibility endpoint,
channel gateway sync, FMP market data, Firecrawl key pool, plugin marketplace,
APNs push, SEC identity) reads deployment-level credentials through this module's
authoritative read APIs so source precedence
(``env > saved > vault_readonly / vault_error > unset``) and single-revision
consistency are guaranteed in one place.
"""

from __future__ import annotations

import contextvars
import hashlib
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal
from urllib.parse import urlsplit

from src.dalton.deployment_credentials import catalog as dc_catalog
from src.dalton.deployment_credentials.catalog import (
    APNS_BUNDLE_IDS_KEY,
    APNS_KEY_ID_KEY,
    APNS_PRIVATE_KEY_KEY,
    APNS_PRIVATE_KEY_PATH_KEY,
    APNS_TEAM_ID_KEY,
    FEISHU_APP_ID_KEY,
    FEISHU_APP_SECRET_KEY,
    FIRECRAWL_API_KEY,
    FMP_API_KEY,
    MAX_FIRECRAWL_WEB_POOL_SIZE,
    PLUGIN_MARKETPLACE_TOKEN_KEY,
    PLUGIN_MARKETPLACE_URL_KEY,
    SEC_IDENTITY_ENV_KEYS,
    SEC_USER_AGENT_KEY,
    firecrawl_slot_key,
    get_credential_group_spec,
    is_firecrawl_pool_key,
    parse_firecrawl_slot,
)
from src.dalton.deployment_credentials.redirect_uri import google_redirect_uri_eligible
from src.dalton.sec_identity import validate_sec_user_agent_header
from src.dalton.services.channel_vault_credentials import (
    DEDICATED_FEISHU_VAULT_KEYS,
    ChannelVaultCredentialError,
    load_dedicated_feishu_vault_credentials,
)
from src.dalton.settings import get_dalton_public_app_url, is_dalton_enabled
from src.server.services.setup_settings import environment as setup_env

logger = logging.getLogger(__name__)

CredentialSource = Literal["env", "saved", "vault_readonly", "vault_error", "unset"]

_EMPTY_MAPPING: Mapping[str, str] = MappingProxyType({})
_FEISHU_APP_KEYS: tuple[str, str] = (FEISHU_APP_ID_KEY, FEISHU_APP_SECRET_KEY)
_VAULT_UNSET_CODES: frozenset[str] = frozenset(
    {"dalton_disabled", "owner_unconfigured", "vault_credentials_missing"}
)
_MAX_VAULT_REQUERIES = 2


@dataclass(frozen=True)
class CredentialSnapshot:
    """Immutable worker-local view of saved deployment settings and preloaded Feishu Vault."""

    revision: int
    values: MappingProxyType[str, str]
    feishu_vault_pair: Mapping[str, str] | None = None
    feishu_vault_error: bool = False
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
    feishu_vault_pair=None,
    feishu_vault_error=False,
    version=0,
)

# Single module-level immutable reference replaced atomically after export(rows) or Vault refresh.
_active_snapshot: CredentialSnapshot = _INITIAL_SNAPSHOT
# Highest revision that completed boot load or refresh() without error in this worker.
_applied_revision: int = 0

# Request-scoped detail for the internal Feishu compatibility endpoint so it preserves
# exact ChannelVaultCredentialError codes without issuing a second Vault DB query.
_last_feishu_vault_error: contextvars.ContextVar[ChannelVaultCredentialError | None] = (
    contextvars.ContextVar("_last_feishu_vault_error", default=None)
)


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
    """Atomically replace the worker's active snapshot via a single reference assignment.

    Advances the snapshot's monotonic ``version`` when a caller installs a snapshot whose
    version is not strictly newer than the active one so older concurrent Vault lookups
    cannot overwrite newer results.
    """
    global _active_snapshot
    if snapshot is not _INITIAL_SNAPSHOT and snapshot.version <= _active_snapshot.version:
        snapshot = CredentialSnapshot(
            revision=snapshot.revision,
            values=snapshot.values,
            feishu_vault_pair=snapshot.feishu_vault_pair,
            feishu_vault_error=snapshot.feishu_vault_error,
            version=_active_snapshot.version + 1,
        )
    _active_snapshot = snapshot


def build_snapshot(
    revision: int,
    rows: Mapping[str, str],
    *,
    feishu_vault_pair: Mapping[str, str] | None = None,
    feishu_vault_error: bool = False,
) -> CredentialSnapshot:
    """Construct an immutable ``CredentialSnapshot`` from read results."""
    frozen_vault = (
        MappingProxyType(dict(feishu_vault_pair))
        if feishu_vault_pair is not None
        else None
    )
    return CredentialSnapshot(
        revision=int(revision),
        values=MappingProxyType(dict(rows)),
        feishu_vault_pair=frozen_vault,
        feishu_vault_error=bool(feishu_vault_error),
        version=_active_snapshot.version + 1,
    )


def update_active_snapshot_vault(
    feishu_vault_pair: Mapping[str, str] | None,
    *,
    feishu_vault_error: bool,
    expected: CredentialSnapshot,
) -> CredentialSnapshot | None:
    """Atomically update the Vault slot of ``_active_snapshot`` when ``expected`` is current or newer.

    Compares ``(revision, version)`` so queries started against an older snapshot never
    overwrite a newer Vault result or a snapshot where ``env`` / ``saved`` owns ``feishu_app``.
    Preserves revision and saved rows while advancing the snapshot version.
    """
    current = _active_snapshot
    if (expected.revision, expected.version) < (current.revision, current.version):
        return None
    if any(setup_env.set_outside_app(key) for key in _FEISHU_APP_KEYS) or any(
        key in current.values for key in _FEISHU_APP_KEYS
    ):
        return None
    frozen_vault = (
        MappingProxyType(dict(feishu_vault_pair))
        if feishu_vault_pair is not None
        else None
    )
    updated = CredentialSnapshot(
        revision=current.revision,
        values=current.values,
        feishu_vault_pair=frozen_vault,
        feishu_vault_error=bool(feishu_vault_error),
        version=max(current.version, expected.version) + 1,
    )
    set_active_snapshot(updated)
    return updated


def reset_active_snapshot_for_test() -> None:
    """Reset the worker snapshot to its empty initial state (test helper)."""
    global _applied_revision
    set_active_snapshot(_INITIAL_SNAPSHOT)
    _applied_revision = 0
    _last_feishu_vault_error.set(None)


def consume_last_feishu_vault_error() -> ChannelVaultCredentialError | None:
    """Return and clear the most recent Vault error captured in this request context."""
    err = _last_feishu_vault_error.get()
    _last_feishu_vault_error.set(None)
    return err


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


def _validate_group_member_value(key: str, raw: str | None) -> tuple[str | None, bool]:
    """Key-aware value validation supporting multiline PEM and space-bearing headers."""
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
    return _validate_credential_value(raw)


def _evaluate_group_from_mapping(
    keys: tuple[str, ...],
    mapping: Mapping[str, str],
    *,
    pair_required: bool,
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
    """Resolve the single-source ordered Firecrawl API key pool (§2.3).

    - Checks whether ANY ``FIRECRAWL_API_KEY`` / ``FIRECRAWL_API_KEY_k`` key in the
      active environment mapping is non-empty after ``.strip()``. Blank/whitespace
      placeholders (such as ``FIRECRAWL_API_KEY=`` copied from ``.env.core.example``)
      count as unset.
    - When any env pool key is non-empty after strip: entire pool locks to
      ``source="env"``, ignoring saved DB pool rows, and walks contiguous non-empty
      slots ``1, 2, 3, ...`` (preserving >16 slots for legacy ``.env``) stopping at
      the first gap and deduplicating in order. If primary slot 1 is empty while a
      backup slot is non-empty, returns ``keys=()`` and
      ``warning="env_backup_without_primary"``.
    - Otherwise uses saved DB pool slots ``1..16`` (when ``DEFAULT_MAX_BATCH >= 2``
      or ``saved_rows_override`` is explicitly provided) stopping at the first gap
      and deduplicating in order.
    """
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
    mapping = setup_env._snapshot() if source == "env" else get_active_snapshot().values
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


async def query_feishu_vault_pair_strict() -> tuple[
    Mapping[str, str] | None,
    bool,
    ChannelVaultCredentialError | None,
]:
    """Query primary admin Vault strictly without mutating ``user_vault_secrets``.

    Returns ``(pair_or_none, vault_error_flag, original_error_or_none)``.
    All Vault and strict primary-admin lookup exceptions are caught here so
    callers in ``setup_settings`` never fail boot or refresh.
    """
    try:
        creds = await load_dedicated_feishu_vault_credentials(strict_admin_lookup=True)
        return MappingProxyType(dict(creds)), False, None
    except ChannelVaultCredentialError as exc:
        if exc.code in _VAULT_UNSET_CODES:
            return None, False, exc
        logger.warning(
            "Dedicated Feishu Vault preload returned error code=%s",
            exc.code,
        )
        return None, True, exc
    except Exception as exc:
        logger.warning(
            "Dedicated Feishu Vault preload raised unexpected error (%s)",
            type(exc).__name__,
        )
        wrapped = ChannelVaultCredentialError(
            "Dedicated Feishu Vault lookup failed.",
            code="vault_unavailable",
            status_code=503,
        )
        return None, True, wrapped


async def preload_feishu_vault_pair(
    rows: Mapping[str, str],
) -> tuple[Mapping[str, str] | None, bool]:
    """Preload primary admin Vault Feishu pair only when neither env nor saved rows hold ``feishu_app``.

    Returns ``(feishu_vault_pair, feishu_vault_error)``. Never raises.
    """
    if any(setup_env.set_outside_app(key) for key in _FEISHU_APP_KEYS):
        return None, False
    if any(key in rows for key in _FEISHU_APP_KEYS):
        return None, False
    pair, vault_error, _err = await query_feishu_vault_pair_strict()
    return pair, vault_error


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
    eff_lock_keys = lock_keys or keys
    env_locked = (
        locked_env_key_for_group(group_name, at_start) is not None
        if group_name == "sec_identity"
        else any(_non_empty_trimmed(at_start, key) for key in eff_lock_keys)
    )
    if env_locked:
        if group_name == "sec_identity":
            ready, values = _evaluate_sec_identity_from_env(at_start)
        elif group_name == "apns":
            ready, values = _evaluate_apns_from_env(at_start)
        else:
            ready, values = _evaluate_group_from_mapping(
                keys, at_start, pair_required=pair_required
            )
        return CredentialGroupResult(
            group=group_name,
            source="env",
            revision=snap.revision,
            ready=ready,
            values=values,
        )
    if group_batch <= dc_catalog.DEFAULT_MAX_BATCH and any(
        key in snap.values for key in keys
    ):
        ready, values = _evaluate_group_from_mapping(
            keys, snap.values, pair_required=pair_required
        )
        return CredentialGroupResult(
            group=group_name,
            source="saved",
            revision=snap.revision,
            ready=ready,
            values=values,
        )
    return None


def _build_vault_result(
    group_name: str,
    keys: tuple[str, ...],
    *,
    pair_required: bool,
    revision: int,
    pair: Mapping[str, str] | None,
    vault_error: bool,
) -> CredentialGroupResult:
    """Build a ``CredentialGroupResult`` from a Vault lookup outcome."""
    if vault_error:
        return CredentialGroupResult(
            group=group_name,
            source="vault_error",
            revision=revision,
            ready=False,
            values=_EMPTY_MAPPING,
        )
    if pair is not None:
        ready, values = _evaluate_group_from_mapping(
            keys, pair, pair_required=pair_required
        )
        return CredentialGroupResult(
            group=group_name,
            source="vault_readonly",
            revision=revision,
            ready=ready,
            values=values,
        )
    return CredentialGroupResult(
        group=group_name,
        source="unset",
        revision=revision,
        ready=False,
        values=_EMPTY_MAPPING,
    )


def get_credential_group(group_name: str) -> CredentialGroupResult:
    """Synchronously read one credential group from the active worker snapshot.

    Enforces single-source precedence per group:
    ``env > saved > vault_readonly / vault_error (feishu_app only) > unset``.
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
    at_start = setup_env._snapshot()

    # 1 & 2. Startup environment lock, then saved DB snapshot at one REPEATABLE READ revision.
    non_vault = _evaluate_non_vault_source(
        group_name,
        spec.keys,
        pair_required=spec.pair_required,
        snap=snap,
        at_start=at_start,
        lock_keys=spec.lock_keys,
        group_batch=spec.batch,
    )
    if non_vault is not None:
        return non_vault

    # 3. Primary admin Vault read-only fallback (Batch 1: feishu_app only).
    if spec.vault_fallback:
        return _build_vault_result(
            group_name,
            spec.keys,
            pair_required=spec.pair_required,
            revision=snap.revision,
            pair=snap.feishu_vault_pair,
            vault_error=snap.feishu_vault_error,
        )

    # 4. Unset.
    return CredentialGroupResult(
        group=group_name,
        source="unset",
        revision=snap.revision,
        ready=False,
        values=_EMPTY_MAPPING,
    )


async def resolve_credential_group(group_name: str) -> CredentialGroupResult:
    """Asynchronously resolve one credential group using the same single-source precedence.

    When ``group_name == "feishu_app"`` and neither startup ``env`` nor ``saved`` rows hold
    any ``feishu_app`` key, queries the primary administrator's Vault live. After every Vault
    lookup, re-evaluates source precedence and snapshot version against the active snapshot;
    if the snapshot advanced, re-queries live up to ``_MAX_VAULT_REQUERIES`` times (2). When
    slot write is rejected because a newer snapshot exists or re-queries are exhausted, returns
    both values and revision strictly from the current snapshot.
    """
    spec = get_credential_group_spec(group_name)
    if spec is None:
        raise ValueError(f"Unknown credential group: {group_name!r}")

    if group_name == "firecrawl_keys":
        return get_credential_group(group_name)

    if spec.vault_fallback:
        _last_feishu_vault_error.set(None)

    snap = get_active_snapshot()
    at_start = setup_env._snapshot()

    # 1 & 2. Startup environment lock or saved DB snapshot.
    non_vault = _evaluate_non_vault_source(
        group_name,
        spec.keys,
        pair_required=spec.pair_required,
        snap=snap,
        at_start=at_start,
        lock_keys=spec.lock_keys,
        group_batch=spec.batch,
    )
    if non_vault is not None:
        return non_vault

    # 3. Live Vault lookup for feishu_app with version-checked worker-slot update.
    if spec.vault_fallback:
        for attempt in range(_MAX_VAULT_REQUERIES + 1):
            pair, vault_error, err = await query_feishu_vault_pair_strict()

            current = get_active_snapshot()
            non_vault = _evaluate_non_vault_source(
                group_name,
                spec.keys,
                pair_required=spec.pair_required,
                snap=current,
                at_start=setup_env._snapshot(),
                lock_keys=spec.lock_keys,
                group_batch=spec.batch,
            )
            if non_vault is not None:
                _last_feishu_vault_error.set(None)
                return non_vault

            if current is not snap and attempt < _MAX_VAULT_REQUERIES:
                snap = current
                continue

            updated = (
                update_active_snapshot_vault(
                    pair,
                    feishu_vault_error=vault_error,
                    expected=snap,
                )
                if current is snap
                else None
            )
            if updated is not None:
                _last_feishu_vault_error.set(err)
                return _build_vault_result(
                    group_name,
                    spec.keys,
                    pair_required=spec.pair_required,
                    revision=updated.revision,
                    pair=pair,
                    vault_error=vault_error,
                )

            # Slot write rejected because a newer snapshot replaced ``snap`` (or source switched
            # to env/saved); derive both values and revision strictly from the current snapshot.
            latest = get_active_snapshot()
            non_vault = _evaluate_non_vault_source(
                group_name,
                spec.keys,
                pair_required=spec.pair_required,
                snap=latest,
                at_start=setup_env._snapshot(),
                lock_keys=spec.lock_keys,
                group_batch=spec.batch,
            )
            if non_vault is not None:
                _last_feishu_vault_error.set(None)
                return non_vault

            if latest.feishu_vault_error:
                _last_feishu_vault_error.set(err if vault_error else None)
            elif (
                latest.feishu_vault_pair is None
                and err is not None
                and err.code in _VAULT_UNSET_CODES
            ):
                _last_feishu_vault_error.set(err)
            else:
                _last_feishu_vault_error.set(None)
            return _build_vault_result(
                group_name,
                spec.keys,
                pair_required=spec.pair_required,
                revision=latest.revision,
                pair=latest.feishu_vault_pair,
                vault_error=latest.feishu_vault_error,
            )

    # 4. Unset.
    return CredentialGroupResult(
        group=group_name,
        source="unset",
        revision=snap.revision,
        ready=False,
        values=_EMPTY_MAPPING,
    )


async def resolve_feishu_app_credentials() -> CredentialGroupResult:
    """Resolve the ``feishu_app`` credential group (live Vault refresh when sourced from Vault)."""
    return await resolve_credential_group("feishu_app")


def get_feishu_event_credentials() -> CredentialGroupResult:
    """Synchronously read the ``feishu_event`` credential group from the active snapshot."""
    return get_credential_group("feishu_event")


def get_marketplace_credentials() -> MarketplaceCredentialSnapshot:
    """Return one revision-bound ``(revision, url, token)`` snapshot for the plugin marketplace.

    Reads from the active deployment credential snapshot when Dalton is enabled and
    ``setup_settings`` has initialized its startup snapshot; otherwise reads the runtime
    process environment (preserving non-Dalton upstream wizard exports).
    """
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


def active_deployment_secret_values() -> tuple[tuple[str, str], ...]:
    """Return ``(env_name, value)`` pairs for active pure-backend deployment secrets (for redaction).

    Includes process environment, startup snapshot (if initialized), active saved
    snapshot rows, dynamic ``FIRECRAWL_API_KEY_k`` slots (including ``k > 16``), and
    the active Feishu Vault slot (``DALTON_FEISHU_APP_SECRET``). Deliberately excludes
    ``FMP_API_KEY`` per §2.3 / §3.2.
    """
    from src.dalton.deployment_credentials.catalog import DEPLOYMENT_SECRET_ENV_NAMES

    snap = get_active_snapshot()
    at_start = setup_env._at_start or _EMPTY_MAPPING
    vault_pair = snap.feishu_vault_pair or _EMPTY_MAPPING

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
            vault_pair.get(name) if name == FEISHU_APP_SECRET_KEY else None,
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
    "CredentialGroupResult",
    "CredentialSnapshot",
    "CredentialSource",
    "DEDICATED_FEISHU_VAULT_KEYS",
    "FirecrawlKeyPoolSnapshot",
    "MarketplaceCredentialSnapshot",
    "active_deployment_secret_values",
    "build_snapshot",
    "consume_last_feishu_vault_error",
    "feishu_app_ready",
    "get_active_snapshot",
    "get_credential_group",
    "get_feishu_event_credentials",
    "get_marketplace_credentials",
    "google_oauth_ready",
    "inspect_feishu_app_incomplete",
    "locked_env_key_for_group",
    "marketplace_url_host",
    "preload_feishu_vault_pair",
    "query_feishu_vault_pair_strict",
    "redact_deployment_secrets",
    "reset_active_snapshot_for_test",
    "resolve_credential_group",
    "resolve_feishu_app_credentials",
    "resolve_firecrawl_key_pool",
    "resolve_fmp_api_key",
    "set_active_snapshot",
    "update_active_snapshot_vault",
]
