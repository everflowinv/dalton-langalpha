"""Lifecycle hooks connecting upstream ``setup_settings`` and ``vault_invalidation`` to Dalton.

Upstream files keep only 1–5 line thin hooks marked ``DALTON-HOOK(deployment-credentials)``
that delegate all Dalton-specific logic here.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from src.dalton.deployment_credentials.catalog import (
    APNS_BUNDLE_IDS_KEY,
    APNS_ENV_LOCK_KEYS,
    APNS_KEY_ID_KEY,
    APNS_PRIVATE_KEY_KEY,
    APNS_PRIVATE_KEY_PATH_KEY,
    APNS_TEAM_ID_KEY,
    BRAND_NAME_KEY,
    DALTON_TIMEZONE_KEY,
    EDGAR_IDENTITY_KEY,
    PLUGIN_MARKETPLACE_TOKEN_KEY,
    PLUGIN_MARKETPLACE_URL_KEY,
    SEC_USER_AGENT_KEY,
)
from src.dalton.deployment_credentials.snapshot import (
    build_snapshot,
    get_applied_revision,
    get_credential_group,
    get_marketplace_credentials,
    mark_applied_revision,
    set_active_snapshot,
)
from src.dalton.deployment_credentials.store import read_settings_snapshot
from src.dalton.deployment_credentials.worker_status import report_worker_applied_state
from src.dalton.sec_identity import resolve_sec_user_agent
from src.dalton.services.channel_vault_credentials import DEDICATED_FEISHU_VAULT_KEYS
from src.dalton.settings import get_dalton_config, is_dalton_enabled

logger = logging.getLogger(__name__)

_DEDICATED_FEISHU_KEY_SET = frozenset(DEDICATED_FEISHU_VAULT_KEYS)
_APNS_KEYS = frozenset(APNS_ENV_LOCK_KEYS)
_MARKETPLACE_KEYS = frozenset({PLUGIN_MARKETPLACE_URL_KEY, PLUGIN_MARKETPLACE_TOKEN_KEY})
_DALTON_CONFIG_CACHE_KEYS = frozenset({DALTON_TIMEZONE_KEY, BRAND_NAME_KEY})

# Tracks whether the in-flight boot/refresh snapshot read (serialized under
# ``setup_settings.apply._lock``) failed to load the team model catalog on a
# cold worker. When True, Class d LLM provider keys keep their env/previous
# values while Batches 1–3 and all other fields still load and export normally.
_snapshot_catalog_unavailable: bool = False


@dataclass(frozen=True)
class DaltonReadState:
    """Consistent snapshot bundle fetched under ``setup_settings.apply._lock``."""

    revision: int
    rows: dict[str, str]
    catalog_unavailable: bool = False


async def read_dalton_snapshot_state() -> DaltonReadState | None:
    """Read ``(revision, rows)`` when Dalton mode is enabled.

    Returns ``None`` when Dalton is disabled so upstream OSS deployments follow
    their original ``read_deployment_settings()`` path unchanged.

    A cold-start team model catalog failure is isolated to catalog-dependent
    LLM provider keys (logged as a warning) so Batches 1–3 and all other
    persisted deployment settings still load and export normally.
    """
    global _snapshot_catalog_unavailable
    if not is_dalton_enabled():
        _snapshot_catalog_unavailable = False
        return None
    from src.dalton.deployment_credentials import catalog as dc_catalog

    catalog_unavailable = False
    try:
        await dc_catalog.ensure_team_catalog_loaded_for_deployment_credentials()
    except Exception as exc:
        catalog_unavailable = True
        logger.warning(
            "Team model catalog unavailable during deployment settings snapshot (%s); "
            "keeping env/previous values for catalog-dependent LLM keys while loading other settings",
            type(exc).__name__,
        )
    _snapshot_catalog_unavailable = catalog_unavailable
    revision, rows = await read_settings_snapshot()
    return DaltonReadState(
        revision=revision,
        rows=rows,
        catalog_unavailable=catalog_unavailable,
    )


def commit_dalton_snapshot(state: DaltonReadState | None) -> None:
    """Atomically install ``state`` as this worker's immutable ``CredentialSnapshot``."""
    global _snapshot_catalog_unavailable
    _snapshot_catalog_unavailable = False
    if state is None:
        return
    rows = state.rows
    if state.catalog_unavailable:
        from src.dalton.deployment_credentials.catalog import (
            catalog_dependent_llm_env_names,
        )

        llm_keys = catalog_dependent_llm_env_names()
        rows = {k: v for k, v in state.rows.items() if k not in llm_keys}
    set_active_snapshot(
        build_snapshot(
            state.revision,
            rows,
        )
    )


def sync_sec_identity_env() -> set[str]:
    """Synchronize ``SEC_USER_AGENT`` and ``EDGAR_IDENTITY`` in ``os.environ`` from the active snapshot.

    Invoked after ``export(rows)`` + ``commit_dalton_snapshot()`` and **before**
    ``_rebuild_config()`` / ``clear_config_cache()`` expands ``plugins/dalton_sec/mcp.json``
    so MCP configs and in-process EDGAR calls always observe the resolved identity (§2.1, §2.4).
    """
    if not is_dalton_enabled():
        return set()
    identity, _configured = resolve_sec_user_agent()
    changed: set[str] = set()
    for key in (SEC_USER_AGENT_KEY, EDGAR_IDENTITY_KEY):
        if os.environ.get(key) != identity:
            os.environ[key] = identity
            changed.add(key)
    return changed


def collect_dalton_snapshot_names(base_names: Iterable[str]) -> tuple[str, ...]:
    """Return startup env names to freeze in ``setup_settings.environment._at_start``.

    In Dalton mode, adds all registered deployment credential fields, compatibility
    aliases (SEC aliases, ``APNS_PRIVATE_KEY_PATH``), and any dynamic
    ``FIRECRAWL_API_KEY_k`` currently present in ``os.environ``.
    """
    if not is_dalton_enabled():
        return tuple(base_names)
    from src.dalton.deployment_credentials.catalog import (
        extra_snapshot_env_names,
        is_firecrawl_pool_key,
    )

    ordered: list[str] = []
    seen: set[str] = set()
    for name in (*base_names, *extra_snapshot_env_names()):
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    for env_key in sorted(os.environ):
        if is_firecrawl_pool_key(env_key) and env_key not in seen:
            seen.add(env_key)
            ordered.append(env_key)
    return tuple(ordered)


def filter_dalton_saved_rows(rows: Mapping[str, str]) -> Mapping[str, str]:
    """Filter saved DB rows to ``batch <= DEFAULT_MAX_BATCH`` when Dalton mode is active."""
    if not is_dalton_enabled():
        return rows
    from src.dalton.deployment_credentials.catalog import (
        allowed_db_setting_names,
        catalog_dependent_llm_env_names,
    )

    allowed = allowed_db_setting_names()
    if _snapshot_catalog_unavailable:
        allowed = allowed - catalog_dependent_llm_env_names()
    return {k: v for k, v in rows.items() if k in allowed}


def apply_dalton_effective_overrides(
    values: dict[str, str | None],
    rows: Mapping[str, str],
    at_start: Mapping[str, str],
) -> dict[str, str | None]:
    """Apply Dalton group-level env locks, whole-pool rules, and owner filtering to ``effective_values``."""
    if not is_dalton_enabled():
        return values

    from src.dalton.deployment_credentials import catalog as dc_catalog
    from src.dalton.deployment_credentials.catalog import (
        APNS_ENV_LOCK_KEYS,
        CREDENTIAL_GROUP_SPECS,
        FIRECRAWL_WEB_POOL_KEYS,
        LlmProviderOwner,
        SEC_IDENTITY_ENV_KEYS,
        SEC_USER_AGENT_KEY,
        catalog_dependent_llm_env_names,
        embedding_shared_llm_env_keys,
        get_field_specs,
        is_field_owner_enabled,
        is_firecrawl_pool_key,
        is_owner_filter_active,
        iter_credential_group_specs,
    )
    from src.dalton.profile import resolve_profile
    from src.dalton.sec_identity import DEFAULT_SEC_USER_AGENT

    # 1. Firecrawl whole-pool trimmed non-empty env lock (blank .env placeholders count as unset).
    fc_env_locked = any(
        is_firecrawl_pool_key(k) and isinstance(v, str) and v.strip()
        for k, v in at_start.items()
    )
    for key in FIRECRAWL_WEB_POOL_KEYS:
        if key not in values:
            continue
        if fc_env_locked:
            raw_env = at_start.get(key)
            cleaned = raw_env.strip() if isinstance(raw_env, str) else ""
            values[key] = cleaned or None
        else:
            raw_db = rows.get(key)
            cleaned_db = raw_db.strip() if isinstance(raw_db, str) else ""
            values[key] = cleaned_db or None

    # 2. SEC 4-alias env lock & derived value alignment with sync_sec_identity_env().
    if SEC_USER_AGENT_KEY in values:
        from src.dalton.sec_identity import validate_sec_user_agent_header

        sec_env_val: str | None = None
        sec_env_locked = False
        for alias in SEC_IDENTITY_ENV_KEYS:
            raw = at_start.get(alias)
            if not isinstance(raw, str):
                continue
            cleaned, header_err = validate_sec_user_agent_header(raw)
            if header_err is not None:
                sec_env_locked = True
                sec_env_val = None
                break
            if cleaned is not None:
                sec_env_locked = True
                sec_env_val = cleaned
                break
        if sec_env_locked:
            values[SEC_USER_AGENT_KEY] = sec_env_val or DEFAULT_SEC_USER_AGENT
        elif SEC_USER_AGENT_KEY in rows:
            cleaned_saved, saved_err = validate_sec_user_agent_header(
                rows[SEC_USER_AGENT_KEY]
            )
            values[SEC_USER_AGENT_KEY] = (
                cleaned_saved if (saved_err is None and cleaned_saved) else DEFAULT_SEC_USER_AGENT
            )
        else:
            values[SEC_USER_AGENT_KEY] = DEFAULT_SEC_USER_AGENT

    # 3. APNs 5-key env lock (including APNS_PRIVATE_KEY_PATH).
    if any(
        isinstance(at_start.get(k), str) and at_start[k].strip()
        for k in APNS_ENV_LOCK_KEYS
    ):
        for key in CREDENTIAL_GROUP_SPECS["apns"].keys:
            if key in values:
                raw_env = at_start.get(key)
                values[key] = raw_env if (isinstance(raw_env, str) and raw_env.strip()) else None

    # 4. General group env lock (static + dynamic *_llm groups when Batch 4+ is open):
    #    if any lock key is set in at_start, ignore DB rows for all members of that group.
    for group_name, spec in iter_credential_group_specs(
        max_batch=dc_catalog.DEFAULT_MAX_BATCH
    ).items():
        if group_name in ("firecrawl_keys", "sec_identity", "apns"):
            continue
        if any(
            isinstance(at_start.get(k), str) and at_start[k].strip()
            for k in spec.lock_keys
        ):
            for key in spec.keys:
                if key in values:
                    raw_env = at_start.get(key)
                    values[key] = raw_env if (isinstance(raw_env, str) and raw_env.strip()) else None

    # 4b. When the team model catalog failed to load on a cold worker, keep
    #     existing process/startup env values for catalog-dependent Class d LLM
    #     keys (never exporting unverified DB rows for potentially delisted
    #     providers) while Batches 1–3 and all non-LLM Batch 4 fields apply normally.
    if _snapshot_catalog_unavailable:
        for llm_key in catalog_dependent_llm_env_names():
            if llm_key in values:
                existing_val = os.environ.get(llm_key)
                if isinstance(existing_val, str) and existing_val.strip():
                    values[llm_key] = existing_val
                else:
                    raw_start = at_start.get(llm_key)
                    values[llm_key] = (
                        raw_start
                        if (isinstance(raw_start, str) and raw_start.strip())
                        else None
                    )

    # 5. Owner-enablement filtering (§2.1): pause runtime export of active
    #    owner-filtered fields (and their compat env-lock aliases such as
    #    GOOGLE_API_KEY) whose owning capability or LLM provider is currently
    #    disabled, while keeping persisted DB rows, startup snapshot, and
    #    sandbox/log redaction intact. Personal-connector credentials
    #    (google_oauth, feishu_event) and fields with owning capabilities
    #    managed outside this page (such as feishu_app via FEISHU_DOCS) stay
    #    unfiltered so admins can maintain credentials independently of personal
    #    capability toggles, and shared keys still needed by active embeddings
    #    (GEMINI_API_KEY / GOOGLE_API_KEY / OPENAI_API_KEY) are preserved while
    #    archive uses them.
    if dc_catalog.DEFAULT_MAX_BATCH >= dc_catalog.OWNER_FILTER_MIN_BATCH:
        active_profile = resolve_profile()
        env_view = dict(os.environ)
        for k, v in at_start.items():
            if isinstance(v, str) and v.strip():
                env_view[k] = v
        for k, v in values.items():
            if v is None:
                env_view.pop(k, None)
            else:
                env_view[k] = v

        shared_embedding_keys = embedding_shared_llm_env_keys(
            env_view, profile=active_profile
        )
        groups_by_name = iter_credential_group_specs(
            max_batch=dc_catalog.DEFAULT_MAX_BATCH
        )
        for field_spec in get_field_specs(
            max_batch=dc_catalog.DEFAULT_MAX_BATCH,
            include_inactive_llm=True,
        ):
            if _snapshot_catalog_unavailable and isinstance(
                field_spec.owner, LlmProviderOwner
            ):
                continue
            if not is_owner_filter_active(field_spec, profile=active_profile):
                continue
            owner_enabled = is_field_owner_enabled(
                field_spec.owner,
                env_view,
                profile=active_profile,
                check_mcp_config=False,
            )
            alias_keys: tuple[str, ...] = ()
            if field_spec.credential_group:
                grp_spec = groups_by_name.get(field_spec.credential_group)
                if grp_spec is not None:
                    alias_keys = tuple(
                        k for k in grp_spec.lock_keys if k not in grp_spec.keys
                    )
            if owner_enabled:
                for alias_key in alias_keys:
                    raw_alias = at_start.get(alias_key)
                    if isinstance(raw_alias, str) and raw_alias.strip():
                        values[alias_key] = raw_alias
                continue
            if (
                isinstance(field_spec.owner, LlmProviderOwner)
                and field_spec.name in shared_embedding_keys
            ):
                for alias_key in alias_keys:
                    if alias_key in shared_embedding_keys:
                        raw_alias = at_start.get(alias_key)
                        if isinstance(raw_alias, str) and raw_alias.strip():
                            values[alias_key] = raw_alias
                continue
            if (
                field_spec.input_kind == "secret_list"
                and field_spec.credential_group == "firecrawl_keys"
            ):
                for slot_key in FIRECRAWL_WEB_POOL_KEYS:
                    if slot_key in values:
                        values[slot_key] = None
            elif field_spec.name in values:
                values[field_spec.name] = None
            for alias_key in alias_keys:
                if alias_key in shared_embedding_keys:
                    continue
                if (
                    alias_key in values
                    or alias_key in os.environ
                    or (
                        isinstance(at_start.get(alias_key), str)
                        and at_start[alias_key].strip()
                    )
                ):
                    values[alias_key] = None

    return values


def _sync_apns_env_mirrors() -> None:
    """Refresh ``src.config.env`` APNs constants from the authoritative ``apns`` group."""
    from src.config import env as config_env

    apns = get_credential_group("apns")
    if apns.source in ("env", "saved") and apns.ready:
        vals = apns.values
        key_id = vals.get(APNS_KEY_ID_KEY, "")
        team_id = vals.get(APNS_TEAM_ID_KEY, "")
        private_key = vals.get(APNS_PRIVATE_KEY_KEY, "")
        private_key_path = vals.get(APNS_PRIVATE_KEY_PATH_KEY, "")
        bundle_ids = tuple(
            b.strip()
            for b in vals.get(APNS_BUNDLE_IDS_KEY, "").split(",")
            if b.strip()
        )
    else:
        key_id = ""
        team_id = ""
        private_key = ""
        private_key_path = ""
        bundle_ids = ()

    config_env.APNS_KEY_ID = key_id
    config_env.APNS_TEAM_ID = team_id
    config_env.APNS_PRIVATE_KEY = private_key
    config_env.APNS_PRIVATE_KEY_PATH = private_key_path
    config_env.APNS_BUNDLE_IDS = bundle_ids
    config_env.APNS_ENABLED = bool(
        key_id and team_id and (private_key or private_key_path) and bundle_ids
    )


def _sync_marketplace_env_mirrors() -> None:
    """Refresh ``src.config.env`` and loaded plugin modules' marketplace constants."""
    from src.config import env as config_env

    mp = get_marketplace_credentials()
    config_env.PLUGIN_MARKETPLACE_URL = mp.url
    config_env.PLUGIN_MARKETPLACE_TOKEN = mp.token

    mp_mod = sys.modules.get("src.server.services.plugins.marketplace")
    if mp_mod is not None:
        mp_mod.PLUGIN_MARKETPLACE_URL = mp.url
    fetch_mod = sys.modules.get("src.server.services.plugins.fetch")
    if fetch_mod is not None:
        fetch_mod.PLUGIN_MARKETPLACE_URL = mp.url
        fetch_mod.PLUGIN_MARKETPLACE_TOKEN = mp.token


def on_deployment_settings_boot_loaded(
    exported: set[str],
    rows: Mapping[str, str],
    revision: int,
) -> None:
    """Post-boot hook invoked after ``export(rows)`` completes during ``load_at_boot()``."""
    _ = (rows, revision)
    if exported & _DALTON_CONFIG_CACHE_KEYS:
        get_dalton_config.cache_clear()
    if exported & _APNS_KEYS:
        _sync_apns_env_mirrors()
    if exported & _MARKETPLACE_KEYS:
        _sync_marketplace_env_mirrors()


def commit_and_notify_boot_loaded(
    state: DaltonReadState | None,
    exported: set[str],
    rows: Mapping[str, str],
) -> set[str]:
    """Commit boot snapshot, sync SEC identity env before config load, and run post-boot hook."""
    if state is None:
        return set()
    commit_dalton_snapshot(state)
    sec_changed = sync_sec_identity_env()
    on_deployment_settings_boot_loaded(exported | sec_changed, rows, state.revision)
    mark_applied_revision(state.revision)
    return sec_changed


async def on_deployment_settings_refreshed(
    changed: set[str],
    rows: Mapping[str, str],
    revision: int,
) -> None:
    """Post-refresh hook invoked before ``_unapplied`` is cleared in ``apply.refresh()``."""
    _ = (rows, revision)
    if changed & _DALTON_CONFIG_CACHE_KEYS:
        get_dalton_config.cache_clear()
    if changed & _APNS_KEYS:
        _sync_apns_env_mirrors()
        from src.server.services.push.apns import replace_apns_client

        await replace_apns_client()
    if changed & _MARKETPLACE_KEYS:
        _sync_marketplace_env_mirrors()


async def report_dalton_boot_applied(state: DaltonReadState | None) -> None:
    """Publish this worker's boot-applied revision heartbeat when Dalton mode is active."""
    if state is None:
        return
    await report_worker_applied_state(applied_revision=state.revision, unapplied=False)


async def report_dalton_refresh_failed(state: DaltonReadState | None = None) -> None:
    """Publish this worker's pending/unapplied heartbeat when ``apply.refresh()`` fails.

    Reports the worker's last applied revision even when failure occurs before
    reading a new snapshot (``state is None``), keeping the worker visible in
    cross-worker aggregation while it continues serving stale config.
    """
    global _snapshot_catalog_unavailable
    _snapshot_catalog_unavailable = False
    _ = state
    if not is_dalton_enabled():
        return
    await report_worker_applied_state(
        applied_revision=get_applied_revision(),
        unapplied=True,
    )


async def notify_dalton_refreshed(
    state: DaltonReadState | None,
    changed: set[str],
    rows: Mapping[str, str],
) -> None:
    """Invoke the post-refresh hook before ``_unapplied`` is cleared when Dalton mode is active."""
    if state is None:
        return
    await on_deployment_settings_refreshed(changed, rows, state.revision)
    mark_applied_revision(state.revision)
    await report_worker_applied_state(applied_revision=state.revision, unapplied=False)


async def on_vault_secrets_changed(secret_names: Iterable[str]) -> None:
    """Refresh deployment settings and broadcast when dedicated Feishu Vault keys mutate.

    Never raises so the caller's vault invalidation pipeline continues unimpeded.
    """
    if not is_dalton_enabled():
        return
    touched = _DEDICATED_FEISHU_KEY_SET & set(secret_names)
    if not touched:
        return

    from src.server.services.setup_settings import apply as setup_apply
    from src.server.services.setup_settings import follow as setup_follow

    try:
        await setup_apply.refresh()
    except Exception as exc:
        logger.warning(
            "Refreshing deployment settings after Vault change failed (%s)",
            type(exc).__name__,
        )
    finally:
        try:
            await setup_follow.publish_changed()
        except Exception as exc:
            logger.warning(
                "Publishing deployment settings change after Vault mutation failed (%s)",
                type(exc).__name__,
            )
