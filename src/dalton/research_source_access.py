"""Per-source external readability policy, DB persistence/audit, discovery, and sandbox filtering.

Design (separation principle):
- Core code contains NO hardcoded Everflow/commercial data source list.
- Source inventory, default ``external_readable``, bilingual labels/descriptions,
  and federated prefixes are read exclusively from:
  1. Built-in / configured research-host connector class declarations;
  2. Extra plugin ``plugin.json`` + connector declarations;
  3. The live ``dalton-research-host`` ``GET /admin/sources`` registry (when
     connector modules are not directly importable in this process).
- Single core fallback rule: **undeclared sources default to not externally
  readable (fail closed to ``False``)**.
- Administrators manage overrides via Settings -> Data Source Access; saved overrides
  live in ``deployment_settings`` under ``DALTON_RESEARCH_SOURCE_EXTERNAL_READABLE``
  (JSON object ``{source_id: bool}``), sharing ``dalton_deployment_settings_meta``
  revisions and the append-only ``dalton_deployment_settings_audit`` trail.
- Both ``dalton-research-host`` and the backend enforce the effective policy using a
  short-TTL cache (default 10s), invalidated immediately on save without restart.
"""

from __future__ import annotations

import ast
import importlib
import json
import logging
import os
import re
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from psycopg.errors import ExternalRoutineInvocationException

from src.dalton.capabilities import (
    BATCH4_HOST_CONNECTOR_ROUTES,
    CapabilityId,
    effective_capabilities,
    extra_research_connector_specs,
    is_research_host_connector_enabled_by_cutover,
)
from src.dalton.deployment_credentials.store import (
    DeploymentSettingConflictError,
    DeploymentSettingEncryptionUnavailableError,
    DeploymentSettingValidationError,
    _ADVISORY_LOCK_KEY,
    _col,
)
from src.dalton.profile import DeploymentProfile, resolve_profile
from src.dalton.research_host.connector_registry import (
    extract_connector_source_meta,
    get_module_declared_connector_classes,
)
from src.dalton.research_host.external_access import (
    RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
    ExternalAccessPolicyCache,
    _EXCLUDED_META_ROUTES,
    normalize_source_id,
    parse_overrides_json,
    resolve_cache_ttl_s,
    resolve_source_external_readable,
    serialize_overrides_json,
    validate_source_id,
)
from src.dalton.settings import (
    get_dalton_research_admin_token,
    get_dalton_research_host_base_url,
    has_explicit_research_host_url,
    is_dalton_enabled,
)
from src.server.database.encryption import encryption_configured, get_encryption_key
from src.server.database.pool import (
    get_db_connection,
    get_or_create_pool,
    open_session_connection,
)

logger = logging.getLogger(__name__)

_MCP_ROUTE_RE = re.compile(r"/mcp/([a-z0-9][a-z0-9_-]{0,63})(?:[/?#]|$)", re.IGNORECASE)
_INTERNAL_ONLY_EXTERNAL_HIDDEN_MCP_SERVERS: frozenset[str] = frozenset(
    {"dalton_discord_history"}
)
_INTERNAL_ONLY_EXTERNAL_HIDDEN_BUNDLED_PLUGINS: frozenset[str] = frozenset(
    {"dalton-discord-history"}
)
_DISCORD_HISTORY_TOKEN_PLACEHOLDER = "${DALTON_DISCORD_HISTORY_MCP_TOKEN}"


# Set only on the per-owner copy the per-user filter makes for an internal member
# or automation; never shipped to the sandbox. The loaded global config already
# holds the expanded token, so the token itself cannot tell owners apart.
_DISCORD_HISTORY_OWNER_MARKER = "X-Dalton-Discord-History-Owner"


def _with_discord_history_token(server: Any) -> Any:
    """Per-owner copy marked as allowed to ship the real Discord history token."""
    if not hasattr(server, "model_copy"):
        return server
    headers = dict(getattr(server, "headers", None) or {})
    headers[_DISCORD_HISTORY_OWNER_MARKER] = "internal"
    return server.model_copy(update={"headers": headers})


def sandbox_discord_history_headers(
    server: Any,
    headers: Any = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return sandbox HTTP headers for ``dalton_discord_history``.

    - Only applies when ``server.name == "dalton_discord_history"``.
    - The real token ships only on the per-owner copy the per-user filter marks for an
      internal-member or automation owner; it never enters the sandbox ``os.environ``.
    - Otherwise (external member, shared workspace holder, or the unfiltered global config)
      the literal placeholder ``Bearer ${DALTON_DISCORD_HISTORY_MCP_TOKEN}`` so
      the channel gateway rejects the call.
    """
    srv_name = str(getattr(server, "name", "") or "").strip()
    if srv_name != "dalton_discord_history":
        return {}
    raw_headers = getattr(server, "headers", None) if headers is None else headers
    if not raw_headers:
        return {}
    raw = dict(raw_headers)
    authorized = raw.get(_DISCORD_HISTORY_OWNER_MARKER) == "internal"
    shipped: dict[str, str] = {}
    for key, value in raw.items():
        if key == _DISCORD_HISTORY_OWNER_MARKER or str(key).lower() != "authorization":
            continue
        text = str(value or "").strip()
        bearer = text[7:].strip() if text.lower().startswith("bearer ") else text
        if authorized and bearer and bearer != _DISCORD_HISTORY_TOKEN_PLACEHOLDER:
            # The loaded config already holds the expanded token.
            shipped[str(key)] = f"Bearer {bearer}"
        else:
            shipped[str(key)] = f"Bearer {_DISCORD_HISTORY_TOKEN_PLACEHOLDER}"
    return shipped


@dataclass(frozen=True)
class DeclaredSource:
    """Normalized source declaration read from a connector class, plugin manifest, or live host."""

    source_id: str
    server_name: str = ""
    required_capabilities: tuple[CapabilityId, ...] = ()
    require_all_capabilities: bool = True
    default_external_readable: bool = False
    label_zh: str = ""
    label_en: str = ""
    description_zh: str = ""
    description_en: str = ""
    prefixes: tuple[str, ...] = ()
    include_in_federated: bool = False
    is_extra_plugin: bool = False
    mcp_servers: tuple[str, ...] = ()
    enabled: bool | None = None


@dataclass(frozen=True)
class SourceCatalog:
    """Unified source declaration snapshot shared by Settings, sandbox filtering, and data map."""

    sources: tuple[DeclaredSource, ...]
    federated_aliases: Mapping[str, tuple[str, ...]]
    from_live_host: bool = False


@dataclass(frozen=True)
class ResearchSourceAccessInfo:
    """Resolved view of one research data source for admin UI & policy enforcement."""

    source_id: str
    server_name: str
    label_zh: str
    label_en: str
    description_zh: str
    description_en: str
    default_external_readable: bool
    external_readable: bool
    overridden: bool
    enabled: bool = True
    is_extra_plugin: bool = False
    prefixes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "server_name": self.server_name,
            "label_zh": self.label_zh,
            "label_en": self.label_en,
            "description_zh": self.description_zh,
            "description_en": self.description_en,
            "default_external_readable": self.default_external_readable,
            "external_readable": self.external_readable,
            "overridden": self.overridden,
            "enabled": self.enabled,
            "is_extra_plugin": self.is_extra_plugin,
            "prefixes": list(self.prefixes),
        }


@dataclass(frozen=True)
class ResearchSourceWriteResult:
    """Outcome of an atomic admin write to research source external-readability overrides."""

    revision: int
    changed_sources: tuple[str, ...]
    overrides: dict[str, bool]


async def read_research_source_overrides(
    *,
    conn: Any = None,
    raise_on_decrypt_error: bool = False,
) -> tuple[int, dict[str, bool], datetime | None]:
    """Read ``(revision, overrides, updated_at)`` from ``deployment_settings`` in Postgres.

    Distinguishes a clean absence of saved overrides (returns ``{}``) from an
    existing row that cannot be decrypted when ``raise_on_decrypt_error=True``.
    """

    async def _run(db_conn: Any) -> tuple[int, dict[str, bool], datetime | None]:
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

                if not encryption_configured():
                    await cur.execute(
                        "SELECT 1 FROM deployment_settings WHERE name = %s",
                        (RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,),
                    )
                    exists_row = await cur.fetchone()
                    if exists_row is not None and raise_on_decrypt_error:
                        raise RuntimeError(
                            f"Encryption key unavailable while reading saved {RESEARCH_SOURCE_EXTERNAL_READABLE_KEY}"
                        )
                    return revision, {}, None
                enc_key = get_encryption_key()
                try:
                    async with db_conn.transaction():
                        await cur.execute(
                            "SELECT pgp_sym_decrypt(value, %s) AS plaintext, updated_at "
                            "FROM deployment_settings WHERE name = %s",
                            (enc_key, RESEARCH_SOURCE_EXTERNAL_READABLE_KEY),
                        )
                        row = await cur.fetchone()
                except ExternalRoutineInvocationException:
                    if raise_on_decrypt_error:
                        raise
                    logger.warning(
                        "Deployment setting %s failed decryption; treating overrides as empty",
                        RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
                    )
                    return revision, {}, None
                if row is None:
                    return revision, {}, None
                plaintext = _col(row, 0, "plaintext")
                updated_at = _col(row, 1, "updated_at")
                return (
                    revision,
                    parse_overrides_json(plaintext if isinstance(plaintext, str) else None),
                    updated_at if isinstance(updated_at, datetime) else None,
                )

    if conn is not None:
        return await _run(conn)
    async with get_db_connection() as owned:
        return await _run(owned)


async def _load_overrides_from_db(*, conn: Any = None) -> dict[str, bool]:
    """Load saved overrides from Postgres using an open pool or direct connection.

    Never swallows DB or decryption errors so ``ExternalAccessPolicyCache`` can
    distinguish a read failure from a clean empty override map.
    """
    if conn is not None:
        _rev, overrides, _ts = await read_research_source_overrides(
            conn=conn,
            raise_on_decrypt_error=True,
        )
        return overrides

    pool = get_or_create_pool()
    if not pool.closed:
        _rev, overrides, _ts = await read_research_source_overrides(
            raise_on_decrypt_error=True,
        )
        return overrides

    direct_conn = await open_session_connection()
    try:
        _rev, overrides, _ts = await read_research_source_overrides(
            conn=direct_conn,
            raise_on_decrypt_error=True,
        )
        return overrides
    finally:
        await direct_conn.close()


async def _bump_workspaces_mcp_config_version() -> None:
    """Best-effort bump so warm sandboxes re-resolve tool wrappers on their next turn."""
    try:
        async with get_db_connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cur:
                    await cur.execute(
                        "UPDATE workspaces SET mcp_config_version = mcp_config_version + 1"
                    )
    except Exception as exc:
        logger.debug(
            "Skipping workspace mcp_config_version bump after source access update (%s)",
            type(exc).__name__,
        )


async def write_research_source_overrides(
    updates: Mapping[str, Any],
    *,
    expected_revision: int | None,
    actor_user_id: str,
    client_ip: str | None = None,
    conn: Any = None,
    notify_host: bool = True,
) -> ResearchSourceWriteResult:
    """Atomically save per-source external-readability overrides and append audit entries.

    Reuses ``deployment_settings``, ``dalton_deployment_settings_meta`` optimistic
    concurrency, and ``dalton_deployment_settings_audit`` (one audit row per changed source).
    """
    if not isinstance(updates, Mapping):
        raise DeploymentSettingValidationError(
            [{"setting_name": "overrides", "reason": "non_printable"}]
        )

    errors: list[dict[str, str]] = []
    normalized_updates: dict[str, bool | None] = {}
    for raw_sid, raw_val in updates.items():
        sid = validate_source_id(raw_sid)
        if sid is None:
            errors.append({"setting_name": "_unknown", "reason": "unknown_setting"})
            continue
        if raw_val is None:
            normalized_updates[sid] = None
        elif isinstance(raw_val, bool):
            normalized_updates[sid] = raw_val
        else:
            errors.append({"setting_name": sid, "reason": "invalid_boolean"})
    if errors:
        raise DeploymentSettingValidationError(errors)

    if not encryption_configured():
        raise DeploymentSettingEncryptionUnavailableError()
    enc_key = get_encryption_key()

    async def _run(db_conn: Any) -> ResearchSourceWriteResult:
        async with db_conn.transaction():
            async with db_conn.cursor() as cur:
                await cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (_ADVISORY_LOCK_KEY,),
                )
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

                if expected_revision is not None and expected_revision != current_revision:
                    raise DeploymentSettingConflictError(
                        "revision_conflict",
                        setting_name=RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
                        current_revision=current_revision,
                    )

                existing_overrides: dict[str, bool] = {}
                had_row = False
                try:
                    async with db_conn.transaction():
                        await cur.execute(
                            "SELECT pgp_sym_decrypt(value, %s) AS plaintext "
                            "FROM deployment_settings WHERE name = %s",
                            (enc_key, RESEARCH_SOURCE_EXTERNAL_READABLE_KEY),
                        )
                        existing_row = await cur.fetchone()
                except ExternalRoutineInvocationException as exc:
                    logger.error(
                        "Failed to decrypt existing %s row during save (%s); aborting write to preserve existing overrides",
                        RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
                        type(exc).__name__,
                    )
                    raise DeploymentSettingConflictError(
                        "decrypt_failed",
                        setting_name=RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
                        current_revision=current_revision,
                    ) from exc
                if existing_row is not None:
                    had_row = True
                    raw_plain = _col(existing_row, 0, "plaintext")
                    existing_overrides = parse_overrides_json(
                        raw_plain if isinstance(raw_plain, str) else None
                    )

                merged = dict(existing_overrides)
                audit_entries: list[tuple[str, str, str, str | None]] = []
                changed_sources: list[str] = []

                for sid, new_val in sorted(normalized_updates.items()):
                    had_sid = sid in existing_overrides
                    old_val = existing_overrides.get(sid)
                    audit_key = f"{RESEARCH_SOURCE_EXTERNAL_READABLE_KEY}:{sid}"
                    if new_val is None:
                        if not had_sid:
                            continue
                        merged.pop(sid, None)
                        changed_sources.append(sid)
                        audit_entries.append((audit_key, "clear", "saved", None))
                    else:
                        if had_sid and old_val is new_val:
                            continue
                        merged[sid] = new_val
                        changed_sources.append(sid)
                        action = "rotate" if had_sid else "set"
                        prev_source = "saved" if had_sid else "unset"
                        fingerprint = f"{sid}={'true' if new_val else 'false'}"
                        audit_entries.append((audit_key, action, prev_source, fingerprint))

                if not audit_entries:
                    return ResearchSourceWriteResult(
                        revision=current_revision,
                        changed_sources=(),
                        overrides=merged,
                    )

                if merged:
                    payload_json = serialize_overrides_json(merged)
                    await cur.execute(
                        """
                        INSERT INTO deployment_settings (name, value, updated_at)
                        VALUES (%s, pgp_sym_encrypt(%s, %s), NOW())
                        ON CONFLICT (name) DO UPDATE
                        SET value = EXCLUDED.value, updated_at = NOW()
                        """,
                        (RESEARCH_SOURCE_EXTERNAL_READABLE_KEY, payload_json, enc_key),
                    )
                elif had_row:
                    await cur.execute(
                        "DELETE FROM deployment_settings WHERE name = %s",
                        (RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,),
                    )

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
                return ResearchSourceWriteResult(
                    revision=new_revision,
                    changed_sources=tuple(changed_sources),
                    overrides=merged,
                )

    if conn is not None:
        result = await _run(conn)
    else:
        async with get_db_connection() as owned:
            result = await _run(owned)

    if result.changed_sources:
        get_backend_external_access_cache().update_overrides(result.overrides)
        invalidate_live_source_catalog_cache()
        if conn is None:
            await _bump_workspaces_mcp_config_version()
        if notify_host:
            await notify_research_host_external_access_refresh(result.overrides)

    return result


_BACKEND_CACHE: ExternalAccessPolicyCache | None = None
_LIVE_CATALOG_CACHE: tuple[float, list[dict[str, Any]], dict[str, tuple[str, ...]]] | None = None


def get_backend_external_access_cache() -> ExternalAccessPolicyCache:
    global _BACKEND_CACHE
    if _BACKEND_CACHE is None:
        _BACKEND_CACHE = ExternalAccessPolicyCache(
            ttl_s=resolve_cache_ttl_s(),
            loader=_load_overrides_from_db,
        )
    return _BACKEND_CACHE


def invalidate_live_source_catalog_cache() -> None:
    global _LIVE_CATALOG_CACHE
    _LIVE_CATALOG_CACHE = None


def invalidate_backend_external_access_cache() -> None:
    if _BACKEND_CACHE is not None:
        _BACKEND_CACHE.invalidate()
    invalidate_live_source_catalog_cache()


async def notify_research_host_external_access_refresh(
    overrides: Mapping[str, bool] | None = None,
    *,
    timeout_s: float = 3.0,
) -> bool:
    """Best-effort push to ``dalton-research-host`` so admin updates apply immediately."""
    if not has_explicit_research_host_url():
        return False
    base_url = get_dalton_research_host_base_url().strip().rstrip("/")
    admin_token = get_dalton_research_admin_token().strip()
    if not base_url or not admin_token:
        return False
    body: dict[str, Any] = {}
    if overrides is not None:
        body["overrides"] = {
            sid: bool(v)
            for k, v in overrides.items()
            if (sid := validate_source_id(k)) is not None and isinstance(v, bool)
        }
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.post(
                f"{base_url}/admin/external-access/refresh",
                headers={
                    "Authorization": f"Bearer {admin_token}",
                    "Content-Type": "application/json",
                },
                json=body,
            )
            return resp.status_code == 200
    except Exception as exc:
        logger.debug(
            "Research host external-access refresh push failed (%s); host TTL cache will sync",
            type(exc).__name__,
        )
        return False


def _inspect_connector_file_external_readable(entry_path: Path | None) -> bool:
    """Safely inspect a plugin's ``connector.py`` AST for ``external_readable = True``.

    Avoids executing arbitrary third-party plugin code in the backend process.
    Undeclared or unparseable files fail closed to ``False``.
    """
    if entry_path is None or not entry_path.is_file():
        return False
    try:
        tree = ast.parse(entry_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            for stmt in node.body:
                if isinstance(stmt, ast.Assign):
                    for tgt in stmt.targets:
                        if isinstance(tgt, ast.Name) and tgt.id == "external_readable":
                            if isinstance(stmt.value, ast.Constant) and stmt.value.value is True:
                                return True
                            if isinstance(stmt.value, ast.Constant) and stmt.value.value is False:
                                return False
                elif isinstance(stmt, ast.AnnAssign):
                    if isinstance(stmt.target, ast.Name) and stmt.target.id == "external_readable":
                        if isinstance(stmt.value, ast.Constant) and stmt.value.value is True:
                            return True
                        if isinstance(stmt.value, ast.Constant) and stmt.value.value is False:
                            return False
    return False


def _read_plugin_manifest_meta(plugin_dir: Path) -> tuple[str, str, bool | None]:
    """Read optional (description, server_desc, declared_external_readable) from plugin.json."""
    manifest_path = plugin_dir / "plugin.json"
    if not manifest_path.is_file():
        return "", "", None
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return "", "", None
    if not isinstance(raw, dict):
        return "", "", None
    top_desc = str(raw.get("description") or "").strip()
    ext = raw.get("extensions") if isinstance(raw.get("extensions"), dict) else {}
    dalton_ext = ext.get("ai.dalton") if isinstance(ext.get("ai.dalton"), dict) else {}
    rc_ext = dalton_ext.get("research_connector") if isinstance(dalton_ext.get("research_connector"), dict) else {}
    declared_ext = rc_ext.get("external_readable") if isinstance(rc_ext.get("external_readable"), bool) else None
    la_ext = ext.get("ai.langalpha") if isinstance(ext.get("ai.langalpha"), dict) else {}
    servers = la_ext.get("servers") if isinstance(la_ext.get("servers"), dict) else {}
    server_desc = ""
    for srv_val in servers.values():
        if isinstance(srv_val, dict) and isinstance(srv_val.get("description"), str) and srv_val["description"].strip():
            server_desc = srv_val["description"].strip()
            break
    return top_desc, server_desc, declared_ext


def _parse_csv_env(raw: str | None) -> list[str]:
    if not raw or not raw.strip():
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def _default_extra_connector_runtime_dir(environ: Mapping[str, str] | None = None) -> Path | None:
    """Locate an optional sibling runtime directory hosting extra connector modules."""
    env = os.environ if environ is None else environ
    raw_code = str(env.get("DALTON_RESEARCH_CODE") or "").strip()
    candidates: list[Path] = []
    if raw_code:
        candidates.append(Path(raw_code).expanduser().resolve())
    candidates.append(Path(__file__).resolve().parents[2] / "scripts" / "dalton" / "research_runtime")
    for candidate in candidates:
        if (candidate / "host_connectors").is_dir():
            return candidate
    return None


def _load_declared_extra_connector_modules(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[Any]:
    """Import configured (or locally present non-Core) host connector modules safely."""
    env = os.environ if environ is None else environ
    active_profile = resolve_profile() if profile is None else profile

    extra_paths = _parse_csv_env(env.get("DALTON_RESEARCH_HOST_EXTRA_PYTHONPATH"))
    if "DALTON_RESEARCH_HOST_EXTRA_MODULES" in env:
        module_names = _parse_csv_env(env.get("DALTON_RESEARCH_HOST_EXTRA_MODULES"))
    elif active_profile is DeploymentProfile.CORE:
        module_names = []
    else:
        runtime_dir = _default_extra_connector_runtime_dir(env)
        if runtime_dir is not None:
            runtime_str = str(runtime_dir)
            if runtime_str not in extra_paths:
                extra_paths.append(runtime_str)
            module_names = ["host_connectors"]
        else:
            module_names = []

    for p in extra_paths:
        if p and p not in sys.path:
            sys.path.insert(0, p)

    loaded_mods: list[Any] = []
    for mod_name in module_names:
        try:
            loaded_mods.append(importlib.import_module(mod_name))
        except Exception as exc:
            logger.debug(
                "Could not import extra research connector module %r directly (%s); will rely on live host or fail-closed defaults",
                mod_name,
                type(exc).__name__,
            )
    return loaded_mods


def _load_legacy_bridge_access_module(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> Any | None:
    """Resolve optional legacy-bridge access policy module from loaded extra connector modules."""
    for mod in _load_declared_extra_connector_modules(profile=profile, environ=environ):
        getter = getattr(mod, "get_legacy_bridge_access_module", None)
        if callable(getter):
            try:
                return getter()
            except Exception as exc:
                logger.debug("Failed to load legacy bridge access module (%s)", type(exc).__name__)
    return None


def _builtin_core_connector_classes() -> tuple[type[Any], ...]:
    """Return built-in open-source Core connector classes directly importable from ``research_host``."""
    from src.dalton.research_host.wiki_store import CompanyWikiConnector

    return (CompanyWikiConnector,)


def _declare_from_connector_cls(cls: type[Any]) -> DeclaredSource | None:
    meta = extract_connector_source_meta(cls)
    if meta is None:
        return None
    mcp_servers = (meta.server_name,) if meta.server_name else ()
    return DeclaredSource(
        source_id=meta.source_id,
        server_name=meta.server_name,
        required_capabilities=meta.required_capabilities,
        require_all_capabilities=meta.require_all_capabilities,
        default_external_readable=meta.default_external_readable,
        label_zh=meta.label_zh or meta.source_id,
        label_en=meta.label_en or meta.source_id,
        description_zh=meta.description_zh,
        description_en=meta.description_en,
        prefixes=meta.prefixes,
        include_in_federated=meta.include_in_federated,
        is_extra_plugin=False,
        mcp_servers=mcp_servers,
    )


def _declare_from_extra_plugin_spec(spec: Any) -> DeclaredSource | None:
    rc = getattr(spec, "research_connector", None)
    if rc is None or not rc.route_id:
        return None
    sid = normalize_source_id(rc.route_id)
    if not sid or sid in _EXCLUDED_META_ROUTES:
        return None
    dm = getattr(spec, "data_map", None)
    plugin_dir = getattr(spec, "plugin_dir", None)
    top_desc, server_desc, manifest_decl = (
        _read_plugin_manifest_meta(plugin_dir) if isinstance(plugin_dir, Path) else ("", "", None)
    )
    rc_ext = getattr(rc, "external_readable", None)
    if isinstance(rc_ext, bool):
        default_ext = rc_ext
    elif manifest_decl is not None:
        default_ext = manifest_decl
    else:
        default_ext = _inspect_connector_file_external_readable(getattr(rc, "entrypoint", None))

    title = str(getattr(dm, "title", "") or "").strip() if dm is not None else ""
    plugin_name = str(getattr(spec, "plugin_name", "") or sid).strip()
    label_zh = str(getattr(rc, "label_zh", "") or "").strip() or title or plugin_name
    label_en = str(getattr(rc, "label_en", "") or "").strip() or plugin_name
    dm_desc = str(getattr(dm, "description", "") or "").strip() if dm is not None else ""
    desc_zh = str(getattr(rc, "description_zh", "") or "").strip() or dm_desc or server_desc or top_desc
    desc_en = str(getattr(rc, "description_en", "") or "").strip() or top_desc or desc_zh

    srv_name = str(getattr(rc, "server_name", "") or "").strip()
    mcp_servers_list: list[str] = []
    if srv_name:
        mcp_servers_list.append(srv_name)
    for m_srv in getattr(spec, "mcp_servers", ()) or ():
        if isinstance(m_srv, str) and m_srv.strip() and m_srv.strip() not in mcp_servers_list:
            mcp_servers_list.append(m_srv.strip())

    prefixes = tuple(str(p).strip().rstrip(":") for p in (getattr(rc, "prefixes", ()) or ()) if str(p).strip().rstrip(":"))
    include_in_fed = bool(dm is not None and getattr(dm, "include_in_all", False))

    return DeclaredSource(
        source_id=sid,
        server_name=srv_name,
        required_capabilities=(),
        require_all_capabilities=False,
        default_external_readable=bool(default_ext),
        label_zh=label_zh,
        label_en=label_en,
        description_zh=desc_zh,
        description_en=desc_en,
        prefixes=prefixes,
        include_in_federated=include_in_fed,
        is_extra_plugin=True,
        mcp_servers=tuple(mcp_servers_list),
    )


def collect_local_source_catalog(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> SourceCatalog:
    """Collect declared research sources from directly importable connectors and plugin manifests."""
    active_profile = resolve_profile() if profile is None else profile
    sources: list[DeclaredSource] = []
    seen: set[str] = set()
    aliases: dict[str, tuple[str, ...]] = {}

    for cls in _builtin_core_connector_classes():
        decl = _declare_from_connector_cls(cls)
        if decl is not None and decl.source_id not in seen:
            seen.add(decl.source_id)
            sources.append(decl)

    for mod in _load_declared_extra_connector_modules(profile=active_profile, environ=environ):
        for cls in get_module_declared_connector_classes(mod):
            decl = _declare_from_connector_cls(cls)
            if decl is not None and decl.source_id not in seen:
                seen.add(decl.source_id)
                sources.append(decl)
        mod_aliases = getattr(mod, "FEDERATED_ALIASES", None)
        if isinstance(mod_aliases, Mapping):
            for alias_name, members in mod_aliases.items():
                if isinstance(alias_name, str) and alias_name.strip() and isinstance(members, Sequence) and not isinstance(members, (str, bytes)):
                    cleaned = tuple(normalize_source_id(m) for m in members if normalize_source_id(m))
                    if cleaned:
                        aliases[alias_name.strip()] = cleaned

    for spec in extra_research_connector_specs(profile=active_profile, environ=environ):
        decl = _declare_from_extra_plugin_spec(spec)
        if decl is not None and decl.source_id not in seen:
            seen.add(decl.source_id)
            sources.append(decl)

    return SourceCatalog(
        sources=tuple(sources),
        federated_aliases=aliases,
        from_live_host=False,
    )


async def fetch_live_research_host_catalog(
    *,
    timeout_s: float = 3.0,
) -> tuple[list[dict[str, Any]], dict[str, tuple[str, ...]]] | None:
    """Query ``GET /admin/sources`` on the live ``dalton-research-host``, or ``None``."""
    if not has_explicit_research_host_url():
        return None
    base_url = get_dalton_research_host_base_url().strip().rstrip("/")
    admin_token = get_dalton_research_admin_token().strip()
    if not base_url or not admin_token:
        return None
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.get(
                f"{base_url}/admin/sources",
                headers={"Authorization": f"Bearer {admin_token}"},
            )
        if resp.status_code != 200:
            return None
        data = resp.json()
        if not isinstance(data, dict):
            return None
        sources = data.get("sources")
        if not isinstance(sources, list):
            return None
        cleaned_sources = [dict(item) for item in sources if isinstance(item, dict)]
        aliases: dict[str, tuple[str, ...]] = {}
        raw_aliases = data.get("federated_aliases")
        if isinstance(raw_aliases, Mapping):
            for k, v in raw_aliases.items():
                if isinstance(k, str) and k.strip() and isinstance(v, Sequence) and not isinstance(v, (str, bytes)):
                    members = tuple(normalize_source_id(m) for m in v if normalize_source_id(m))
                    if members:
                        aliases[k.strip()] = members
        return cleaned_sources, aliases
    except Exception as exc:
        logger.debug("Live research-host /admin/sources query failed (%s)", type(exc).__name__)
    return None


async def fetch_live_research_host_sources(
    *,
    timeout_s: float = 3.0,
) -> list[dict[str, Any]] | None:
    """Query ``GET /admin/sources`` on the live ``dalton-research-host``, or ``None``."""
    fetched = await fetch_live_research_host_catalog(timeout_s=timeout_s)
    if fetched is None:
        return None
    return fetched[0]


async def _get_cached_live_host_catalog(
    *,
    force_refresh: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, tuple[str, ...]]] | None:
    """Return cached ``GET /admin/sources`` response within the short policy TTL."""
    global _LIVE_CATALOG_CACHE
    ttl_s = resolve_cache_ttl_s()
    now = time.monotonic()
    if not force_refresh and _LIVE_CATALOG_CACHE is not None:
        cached_at, cached_sources, cached_aliases = _LIVE_CATALOG_CACHE
        if (now - cached_at) < ttl_s:
            return cached_sources, cached_aliases
    fetched = await fetch_live_research_host_catalog()
    if fetched is not None:
        _LIVE_CATALOG_CACHE = (now, fetched[0], fetched[1])
        return fetched
    return None


def _catalog_from_live_payload(
    live_sources: Sequence[Mapping[str, Any]],
    live_aliases: Mapping[str, tuple[str, ...]],
    local_catalog: SourceCatalog,
) -> SourceCatalog:
    local_by_id = {d.source_id: d for d in local_catalog.sources}
    declared: list[DeclaredSource] = []
    seen: set[str] = set()

    for raw in live_sources:
        sid = validate_source_id(raw.get("source_id"))
        if sid is None or sid in seen:
            continue
        seen.add(sid)
        loc = local_by_id.get(sid)
        server_name = str(raw.get("server_name") or "").strip() or (loc.server_name if loc else "")
        raw_lzh = str(raw.get("label_zh") or "").strip()
        raw_len = str(raw.get("label_en") or "").strip()
        raw_dzh = str(raw.get("description_zh") or "").strip()
        raw_den = str(raw.get("description_en") or "").strip()

        label_zh = (
            raw_lzh
            if raw_lzh and raw_lzh != sid
            else ((loc.label_zh if loc and loc.label_zh else "") or raw_lzh or sid)
        )
        label_en = (
            raw_len
            if raw_len and raw_len != sid
            else ((loc.label_en if loc and loc.label_en else "") or raw_len or sid)
        )
        desc_zh = raw_dzh or (loc.description_zh if loc else "")
        desc_en = raw_den or (loc.description_en if loc else "")

        raw_prefixes = raw.get("prefixes")
        prefixes = (
            tuple(str(p).strip().rstrip(":") for p in raw_prefixes if str(p).strip().rstrip(":"))
            if isinstance(raw_prefixes, Sequence) and not isinstance(raw_prefixes, (str, bytes))
            else ()
        )
        if not prefixes and loc is not None:
            prefixes = loc.prefixes

        mcp_servers: list[str] = []
        if server_name:
            mcp_servers.append(server_name)
        if loc is not None:
            for m in loc.mcp_servers:
                if m and m not in mcp_servers:
                    mcp_servers.append(m)

        declared.append(
            DeclaredSource(
                source_id=sid,
                server_name=server_name,
                required_capabilities=loc.required_capabilities if loc else (),
                require_all_capabilities=loc.require_all_capabilities if loc else True,
                default_external_readable=bool(raw.get("default_external_readable") is True),
                label_zh=label_zh,
                label_en=label_en,
                description_zh=desc_zh,
                description_en=desc_en,
                prefixes=prefixes,
                include_in_federated=bool(
                    raw.get("include_in_federated") is True
                    or (loc.include_in_federated if loc else False)
                ),
                is_extra_plugin=bool(
                    raw.get("is_extra_plugin", loc.is_extra_plugin if loc else False)
                ),
                mcp_servers=tuple(mcp_servers),
                enabled=bool(raw.get("enabled", True)),
            )
        )

    merged_aliases = dict(local_catalog.federated_aliases)
    merged_aliases.update(live_aliases)
    return SourceCatalog(
        sources=tuple(declared),
        federated_aliases=merged_aliases,
        from_live_host=True,
    )


async def resolve_source_catalog_async(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    fetch_live: bool = True,
    force_refresh_live: bool = False,
) -> SourceCatalog:
    """Resolve the authoritative source catalog (live host ``/admin/sources`` if reachable, else local declarations)."""
    active_profile = resolve_profile() if profile is None else profile
    local_catalog = collect_local_source_catalog(profile=active_profile, environ=environ)
    if fetch_live and has_explicit_research_host_url() and get_dalton_research_admin_token().strip():
        live = await _get_cached_live_host_catalog(force_refresh=force_refresh_live)
        if live is not None:
            return _catalog_from_live_payload(live[0], live[1], local_catalog)
    return local_catalog


def _build_source_info(
    decl: DeclaredSource,
    *,
    overrides: Mapping[str, bool],
    enabled: bool = True,
) -> ResearchSourceAccessInfo:
    norm_id = normalize_source_id(decl.source_id)
    overridden = norm_id in overrides
    effective = resolve_source_external_readable(
        norm_id,
        default=decl.default_external_readable,
        overrides=overrides,
    )
    return ResearchSourceAccessInfo(
        source_id=norm_id,
        server_name=decl.server_name,
        label_zh=decl.label_zh or norm_id,
        label_en=decl.label_en or norm_id,
        description_zh=decl.description_zh,
        description_en=decl.description_en,
        default_external_readable=bool(decl.default_external_readable),
        external_readable=effective,
        overridden=overridden,
        enabled=bool(enabled),
        is_extra_plugin=bool(decl.is_extra_plugin),
        prefixes=decl.prefixes,
    )


def _is_declared_source_enabled_locally(
    decl: DeclaredSource,
    active_caps: frozenset[CapabilityId],
    *,
    profile: DeploymentProfile,
    environ: Mapping[str, str] | None = None,
) -> bool:
    if decl.is_extra_plugin:
        return True
    if decl.required_capabilities:
        if decl.require_all_capabilities:
            if not all(cap in active_caps for cap in decl.required_capabilities):
                return False
        else:
            if not any(cap in active_caps for cap in decl.required_capabilities):
                return False
    if decl.source_id in BATCH4_HOST_CONNECTOR_ROUTES:
        return is_research_host_connector_enabled_by_cutover(
            decl.source_id,
            profile=profile,
            environ=environ,
        )
    return True


def discover_local_research_sources(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    overrides: Mapping[str, bool] | None = None,
) -> list[ResearchSourceAccessInfo]:
    """Build the deployed research source list from local connector & plugin declarations."""
    active_profile = resolve_profile() if profile is None else profile
    active_caps = effective_capabilities(profile=active_profile, environ=environ)
    eff_overrides = overrides or {}
    catalog = collect_local_source_catalog(profile=active_profile, environ=environ)
    results: list[ResearchSourceAccessInfo] = []
    for decl in catalog.sources:
        if not _is_declared_source_enabled_locally(
            decl,
            active_caps,
            profile=active_profile,
            environ=environ,
        ):
            continue
        results.append(_build_source_info(decl, overrides=eff_overrides, enabled=True))
    return results


async def list_research_sources_with_overrides(
    *,
    conn: Any = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    fetch_live: bool = True,
) -> tuple[int, list[ResearchSourceAccessInfo]]:
    """Return ``(revision, sources)`` combining live registry (or local discovery) + DB overrides."""
    revision, overrides, _ts = await read_research_source_overrides(conn=conn)
    active_profile = resolve_profile() if profile is None else profile
    catalog = await resolve_source_catalog_async(
        profile=active_profile,
        environ=environ,
        fetch_live=fetch_live,
        force_refresh_live=fetch_live,
    )
    if catalog.from_live_host:
        return revision, [
            _build_source_info(
                decl,
                overrides=overrides,
                enabled=bool(decl.enabled if decl.enabled is not None else True),
            )
            for decl in catalog.sources
        ]

    active_caps = effective_capabilities(profile=active_profile, environ=environ)
    items: list[ResearchSourceAccessInfo] = []
    for decl in catalog.sources:
        if not _is_declared_source_enabled_locally(
            decl,
            active_caps,
            profile=active_profile,
            environ=environ,
        ):
            continue
        items.append(_build_source_info(decl, overrides=overrides, enabled=True))
    return revision, items


def get_external_unreadable_mcp_server_names(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    overrides: Mapping[str, bool] | None = None,
    fail_closed_all: bool = False,
    catalog: SourceCatalog | None = None,
) -> frozenset[str]:
    """Return MCP server names hidden from external users based on declared sources + overrides."""
    eff_overrides = overrides or {}
    active_catalog = (
        catalog
        if catalog is not None
        else collect_local_source_catalog(profile=profile, environ=environ)
    )
    hidden: set[str] = set()
    for decl in active_catalog.sources:
        if fail_closed_all or not resolve_source_external_readable(
            decl.source_id,
            default=decl.default_external_readable,
            overrides=eff_overrides,
        ):
            if decl.server_name:
                hidden.add(decl.server_name)
            for srv in decl.mcp_servers:
                if srv:
                    hidden.add(srv)
    return frozenset(hidden)


def get_external_unreadable_source_ids(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    overrides: Mapping[str, bool] | None = None,
    fail_closed_all: bool = False,
    catalog: SourceCatalog | None = None,
) -> frozenset[str]:
    """Return research source IDs hidden from external users based on declared sources + overrides."""
    eff_overrides = overrides or {}
    active_catalog = (
        catalog
        if catalog is not None
        else collect_local_source_catalog(profile=profile, environ=environ)
    )
    hidden: set[str] = set()
    for decl in active_catalog.sources:
        if fail_closed_all or not resolve_source_external_readable(
            decl.source_id,
            default=decl.default_external_readable,
            overrides=eff_overrides,
        ):
            hidden.add(decl.source_id)
    return frozenset(hidden)


async def resolve_external_unreadable_source_ids_async(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> frozenset[str]:
    """Async helper for data-map & turn callers: combines live/local catalog with DB overrides."""
    overrides, fail_closed_all = await _load_backend_external_policy()
    catalog = await resolve_source_catalog_async(profile=profile, environ=environ)
    return get_external_unreadable_source_ids(
        profile=profile,
        environ=environ,
        overrides=overrides,
        fail_closed_all=fail_closed_all,
        catalog=catalog,
    )


def _extract_research_host_route_from_server(server_config: Any) -> tuple[bool, str | None]:
    """Return ``(targets_research_host, route_id_or_none)`` for an MCP server config object."""
    raw_url = str(getattr(server_config, "url", "") or "").strip()
    raw_headers = getattr(server_config, "headers", None) or {}
    raw_hdr_text = (
        " ".join(str(v) for v in raw_headers.values())
        if isinstance(raw_headers, Mapping)
        else ""
    )
    base_url = get_dalton_research_host_base_url().strip().rstrip("/")
    targets_host = (
        "DALTON_RESEARCH_HOST_URL" in raw_url
        or "DALTON_RESEARCH_HOST_BASE_URL" in raw_url
        or "DALTON_RESEARCH_HOST_TOKEN" in raw_hdr_text
        or (bool(base_url) and raw_url.rstrip("/").startswith(base_url + "/mcp/"))
    )
    if not targets_host:
        return False, None
    match = _MCP_ROUTE_RE.search(raw_url)
    if match:
        return True, normalize_source_id(match.group(1))
    return True, None


def _is_undeclared_research_host_server_hidden(
    server_config: Any,
    *,
    declared_server_names: set[str],
    declared_by_id: Mapping[str, DeclaredSource],
    overrides: Mapping[str, bool],
    fail_closed_all: bool,
) -> bool:
    """Enforce fail-closed default for any research-host MCP server absent from declarations."""
    srv_name = str(getattr(server_config, "name", "") or "").strip()
    if srv_name == "dalton_research_all" or srv_name in declared_server_names:
        return False
    targets_host, route_id = _extract_research_host_route_from_server(server_config)
    if not targets_host:
        return False
    if route_id in _EXCLUDED_META_ROUTES:
        return False
    if not route_id:
        return True
    decl = declared_by_id.get(route_id)
    default_ext = decl.default_external_readable if decl is not None else False
    if fail_closed_all:
        return True
    return not resolve_source_external_readable(route_id, default=default_ext, overrides=overrides)


def sanitize_federated_tools_for_external(
    tools: Sequence[Any],
    *,
    unreadable_sources: frozenset[str] | set[str],
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    catalog: SourceCatalog | None = None,
) -> list[Any]:
    """Filter/rewrite ``dalton_research_all`` tool descriptions so external users never see unreadable sources."""
    unreadable = {normalize_source_id(s) for s in unreadable_sources if normalize_source_id(s)}
    if not tools or not unreadable:
        return list(tools)

    active_catalog = (
        catalog
        if catalog is not None
        else collect_local_source_catalog(profile=profile, environ=environ)
    )

    federated_candidates: list[str] = []
    prefixes_by_source: dict[str, tuple[str, ...]] = {}
    for decl in active_catalog.sources:
        sid = decl.source_id
        if decl.prefixes:
            prefixes_by_source[sid] = decl.prefixes
        if decl.include_in_federated and sid not in unreadable and sid not in federated_candidates:
            federated_candidates.append(sid)

    if not federated_candidates:
        return []

    readable_prefixes: list[str] = []
    seen_prefs: set[str] = set()
    for sid in federated_candidates:
        for pref in prefixes_by_source.get(sid, ()):
            if pref not in seen_prefs:
                seen_prefs.add(pref)
                readable_prefixes.append(f"'{pref}:'")
    if readable_prefixes:
        readable_prefixes.append("'image:'")
    prefix_desc = ", ".join(readable_prefixes) if readable_prefixes else "enabled document prefixes"
    sources_desc = ", ".join(federated_candidates)
    alias_members = active_catalog.federated_aliases

    def _clone_tool(tool: Any, *, description: str, input_schema: dict[str, Any]) -> Any:
        if isinstance(tool, Mapping):
            copied = dict(tool)
            copied["description"] = description
            if "input_schema" in copied:
                copied["input_schema"] = input_schema
            else:
                copied["inputSchema"] = input_schema
            return copied
        if hasattr(tool, "to_dict") and hasattr(tool, "server_name"):
            from ptc_agent.core.mcp_schema import MCPToolInfo

            return MCPToolInfo(
                name=tool.name,
                description=description,
                input_schema=input_schema,
                server_name=tool.server_name,
            )
        return tool

    def _sanitize_schema(raw_schema: Any) -> dict[str, Any]:
        if not isinstance(raw_schema, Mapping):
            return {}
        schema = json.loads(json.dumps(dict(raw_schema)))
        props = schema.get("properties")
        if isinstance(props, dict) and isinstance(props.get("document"), dict):
            props["document"]["description"] = f"Prefixed document ID ({prefix_desc})"
        return schema

    sanitized: list[Any] = []
    for tool in tools:
        t_name = str(tool.get("name") if isinstance(tool, Mapping) else getattr(tool, "name", "") or "").strip()
        raw_schema = (
            tool.get("input_schema", tool.get("inputSchema", {}))
            if isinstance(tool, Mapping)
            else getattr(tool, "input_schema", {})
        )
        schema = _sanitize_schema(raw_schema)
        if t_name == "search":
            desc = f"Federated search across enabled research sources ({sources_desc})."
            sanitized.append(_clone_tool(tool, description=desc, input_schema=schema))
        elif t_name == "read":
            desc = f"Read a document by prefix ({prefix_desc}) with per-source capability check."
            sanitized.append(_clone_tool(tool, description=desc, input_schema=schema))
        elif t_name == "get_document":
            desc = f"Alias of `read` for prefix-dispatched document retrieval ({prefix_desc})."
            sanitized.append(_clone_tool(tool, description=desc, input_schema=schema))
        elif t_name == "list":
            desc = f"List recent documents across enabled local research libraries ({sources_desc})."
            sanitized.append(_clone_tool(tool, description=desc, input_schema=schema))
        elif t_name in alias_members:
            active_members = [m for m in alias_members[t_name] if m not in unreadable]
            if not active_members:
                continue
            desc = f"Compatibility alias querying enabled sources among {', '.join(active_members)}."
            sanitized.append(_clone_tool(tool, description=desc, input_schema=schema))
        else:
            raw_desc = str(
                tool.get("description") if isinstance(tool, Mapping) else getattr(tool, "description", "") or ""
            )
            if any(bad in raw_desc.lower() for bad in unreadable):
                continue
            sanitized.append(_clone_tool(tool, description=raw_desc, input_schema=schema))
    return sanitized


def attach_host_discovery_caller_headers(
    server_config: Any,
    headers: dict[str, str],
) -> None:
    """Attach a signed ``tier="internal"`` caller token for backend startup discovery of ``dalton-research-host``.

    Only runs in the backend process (which holds the admin signing secret) and only
    when ``server_config`` targets the configured research host (or declares
    ``DALTON_RESEARCH_HOST_TOKEN`` / ``DALTON_RESEARCH_HOST_URL`` / bridge token).
    """
    if not isinstance(headers, dict):
        return
    if any(k.lower() == "x-dalton-caller-token" for k in headers):
        return
    raw_url = str(getattr(server_config, "url", "") or "").strip()
    raw_headers = getattr(server_config, "headers", None) or {}
    raw_hdr_text = " ".join(str(v) for v in raw_headers.values()) if isinstance(raw_headers, Mapping) else ""
    base_url = get_dalton_research_host_base_url().strip().rstrip("/")
    srv_name = str(getattr(server_config, "name", "") or "").strip()
    targets_host = (
        "DALTON_RESEARCH_HOST_URL" in raw_url
        or "DALTON_RESEARCH_HOST_BASE_URL" in raw_url
        or "DALTON_RESEARCH_HOST_TOKEN" in raw_hdr_text
        or "DALTON_RESEARCHDATA_URL" in raw_url
        or "DALTON_BRIDGE_TOKEN" in raw_hdr_text
        or srv_name == "researchdata"
        or (bool(base_url) and raw_url.rstrip("/").startswith(base_url + "/mcp/"))
    )
    if not targets_host:
        return
    from src.dalton.sandbox_caller_identity import sign_caller_token

    tok = sign_caller_token({"user": "backend-discovery", "tier": "internal"})
    if tok:
        headers["X-Dalton-Caller-Scope"] = "per-request"
        headers["X-Dalton-Caller-Token"] = tok


async def _load_backend_external_policy() -> tuple[dict[str, bool], bool]:
    """Return ``(overrides, fail_closed_all)`` from the backend policy cache."""
    loaded = await get_backend_external_access_cache().get_overrides_or_none()
    if loaded is None:
        return {}, True
    return loaded, False


def _declared_server_indexes(
    catalog: SourceCatalog,
) -> tuple[set[str], dict[str, DeclaredSource]]:
    declared_servers: set[str] = set()
    by_id: dict[str, DeclaredSource] = {}
    for decl in catalog.sources:
        by_id[decl.source_id] = decl
        if decl.server_name:
            declared_servers.add(decl.server_name)
        for srv in decl.mcp_servers:
            if srv:
                declared_servers.add(srv)
    return declared_servers, by_id


async def filter_builtin_mcp_servers_for_user(
    servers: Sequence[Any],
    user_id: str | None,
    *,
    caller_user_id: str | None = None,
    allow_holder_superset: bool = False,
) -> list[Any]:
    """Hide external-unreadable research MCP servers from external users' sandboxes & lists.

    Internal/admin users and non-Dalton OSS builds receive ``servers`` unchanged.
    Shared-workspace holders are NOT bypassed unless ``allow_holder_superset=True``
    is passed for computer-level provisioning (where per-turn filtering enforces
    each turn member's tier).
    """
    server_list = list(servers)
    if not server_list or not is_dalton_enabled():
        return server_list

    effective_uid = caller_user_id if caller_user_id is not None else user_id
    owner_is_holder = False
    if user_id:
        try:
            from src.server.database.shared_workspaces import is_holder

            owner_is_holder = bool(is_holder(user_id))
        except Exception:
            owner_is_holder = False

    if allow_holder_superset and caller_user_id is None and owner_is_holder:
        # Keep research-host servers in the holder superset (research-host
        # enforces per-request caller tier via X-Dalton-Caller-Token), but
        # shared workspaces never expose dalton_discord_history.
        return [
            s
            for s in server_list
            if getattr(s, "name", None) not in _INTERNAL_ONLY_EXTERNAL_HIDDEN_MCP_SERVERS
        ]

    from src.dalton.sandbox_caller_identity import resolve_caller_tier

    tier = await resolve_caller_tier(effective_uid)
    if tier in ("admin", "internal"):
        if owner_is_holder:
            return [
                s
                for s in server_list
                if getattr(s, "name", None) not in _INTERNAL_ONLY_EXTERNAL_HIDDEN_MCP_SERVERS
            ]
        return [
            _with_discord_history_token(s)
            if getattr(s, "name", None) == "dalton_discord_history"
            else s
            for s in server_list
        ]

    overrides, fail_closed_all = await _load_backend_external_policy()
    catalog = await resolve_source_catalog_async()
    hidden_servers = (
        get_external_unreadable_mcp_server_names(
            overrides=overrides,
            fail_closed_all=fail_closed_all,
            catalog=catalog,
        )
        | _INTERNAL_ONLY_EXTERNAL_HIDDEN_MCP_SERVERS
    )
    declared_servers, declared_by_id = _declared_server_indexes(catalog)
    kept: list[Any] = []
    for s in server_list:
        srv_name = getattr(s, "name", None)
        if srv_name in hidden_servers:
            continue
        if _is_undeclared_research_host_server_hidden(
            s,
            declared_server_names=declared_servers,
            declared_by_id=declared_by_id,
            overrides=overrides,
            fail_closed_all=fail_closed_all,
        ):
            continue
        kept.append(s)
    return kept


async def is_builtin_mcp_server_hidden_for_user(
    server_name: str,
    user_id: str | None,
) -> bool:
    """Return True when ``server_name`` must be hidden from ``user_id``."""
    if not server_name or not is_dalton_enabled():
        return False
    from src.dalton.sandbox_caller_identity import resolve_caller_tier

    tier = await resolve_caller_tier(user_id)
    if tier in ("admin", "internal"):
        return False
    overrides, fail_closed_all = await _load_backend_external_policy()
    catalog = await resolve_source_catalog_async()
    hidden_servers = (
        get_external_unreadable_mcp_server_names(
            overrides=overrides,
            fail_closed_all=fail_closed_all,
            catalog=catalog,
        )
        | _INTERNAL_ONLY_EXTERNAL_HIDDEN_MCP_SERVERS
    )
    if server_name in hidden_servers:
        return True
    declared_servers, declared_by_id = _declared_server_indexes(catalog)
    if server_name not in declared_servers:
        try:
            from src.server.app import setup as server_setup

            cfg = getattr(server_setup, "agent_config", None)
            cfg_servers = getattr(getattr(cfg, "mcp", None), "servers", ()) or ()
            for srv in cfg_servers:
                if getattr(srv, "name", None) == server_name:
                    return _is_undeclared_research_host_server_hidden(
                        srv,
                        declared_server_names=declared_servers,
                        declared_by_id=declared_by_id,
                        overrides=overrides,
                        fail_closed_all=fail_closed_all,
                    )
        except Exception:
            pass
    return False


async def filter_bundled_plugins_for_user(
    plugins: Sequence[Any],
    user_id: str | None,
) -> list[Any]:
    """Hide bundled research plugins whose MCP servers are all unreadable by external users."""
    plugin_list = list(plugins)
    if not plugin_list or not is_dalton_enabled():
        return plugin_list

    from src.dalton.sandbox_caller_identity import resolve_caller_tier

    tier = await resolve_caller_tier(user_id)
    if tier in ("admin", "internal"):
        return plugin_list

    overrides, fail_closed_all = await _load_backend_external_policy()
    catalog = await resolve_source_catalog_async()
    hidden_servers = set(
        get_external_unreadable_mcp_server_names(
            overrides=overrides,
            fail_closed_all=fail_closed_all,
            catalog=catalog,
        )
    )
    hidden_servers.update(_INTERNAL_ONLY_EXTERNAL_HIDDEN_MCP_SERVERS)
    declared_servers, declared_by_id = _declared_server_indexes(catalog)
    try:
        from src.server.app import setup as server_setup

        cfg = getattr(server_setup, "agent_config", None)
        for srv in getattr(getattr(cfg, "mcp", None), "servers", ()) or ():
            if _is_undeclared_research_host_server_hidden(
                srv,
                declared_server_names=declared_servers,
                declared_by_id=declared_by_id,
                overrides=overrides,
                fail_closed_all=fail_closed_all,
            ):
                s_name = getattr(srv, "name", "")
                if s_name:
                    hidden_servers.add(s_name)
    except Exception:
        pass
    if not hidden_servers and not _INTERNAL_ONLY_EXTERNAL_HIDDEN_BUNDLED_PLUGINS:
        return plugin_list

    kept: list[Any] = []
    for plugin in plugin_list:
        plugin_name = str(getattr(plugin, "name", "") or "").strip()
        normalized_plugin_name = plugin_name.replace("_", "-") if "_" in plugin_name else plugin_name
        if normalized_plugin_name in _INTERNAL_ONLY_EXTERNAL_HIDDEN_BUNDLED_PLUGINS:
            continue
        comps = getattr(plugin, "components", None) or ()
        mcp_names = [
            getattr(c, "name", "")
            for c in comps
            if getattr(c, "kind", None) == "mcp" and getattr(c, "name", "")
        ]
        if mcp_names and all(name in hidden_servers for name in mcp_names):
            continue
        kept.append(plugin)
    return kept


class _FilteredMCPRegistry:
    """Non-mutating per-turn read-only view of an ``MCPRegistry`` for external callers.

    Hides external-unreadable built-in research servers and sanitizes
    ``dalton_research_all`` and legacy ``researchdata`` tool definitions without
    modifying the shared session.
    """

    def __init__(
        self,
        inner: Any,
        *,
        hidden_servers: frozenset[str],
        unreadable_sources: frozenset[str],
        catalog: SourceCatalog,
        legacy_unreadable_sources: frozenset[str] | None = None,
        legacy_sanitizer: Any = None,
    ) -> None:
        self._inner = inner
        self._hidden_servers = frozenset(hidden_servers)
        self._unreadable_sources = frozenset(unreadable_sources)
        self._catalog = catalog
        self._legacy_unreadable_sources = (
            frozenset(legacy_unreadable_sources)
            if legacy_unreadable_sources is not None
            else frozenset(unreadable_sources)
        )
        self._legacy_sanitizer = legacy_sanitizer
        inner_cfg = getattr(inner, "config", None)
        if inner_cfg is not None and hasattr(inner_cfg, "mcp"):
            kept_servers = [
                s for s in inner_cfg.mcp.servers if getattr(s, "name", None) not in self._hidden_servers
            ]
            if hasattr(inner_cfg, "model_copy") and hasattr(inner_cfg.mcp, "model_copy"):
                self.config = inner_cfg.model_copy(
                    update={"mcp": inner_cfg.mcp.model_copy(update={"servers": kept_servers})}
                )
            else:
                self.config = inner_cfg
        else:
            self.config = inner_cfg

    @property
    def frozen(self) -> bool:
        return bool(getattr(self._inner, "frozen", True))

    @property
    def builtin_registry(self) -> Any:
        return getattr(self._inner, "builtin_registry", self._inner)

    @property
    def connectors(self) -> dict[str, Any]:
        return {
            name: conn
            for name, conn in getattr(self._inner, "connectors", {}).items()
            if name not in self._hidden_servers
        }

    def get_all_tools(self) -> dict[str, list[Any]]:
        out: dict[str, list[Any]] = {}
        for name, tools in self._inner.get_all_tools().items():
            if name in self._hidden_servers:
                continue
            if name == "dalton_research_all":
                sanitized = sanitize_federated_tools_for_external(
                    tools,
                    unreadable_sources=self._unreadable_sources,
                    catalog=self._catalog,
                )
                if sanitized:
                    out[name] = sanitized
                continue
            if name == "researchdata":
                if callable(self._legacy_sanitizer):
                    sanitized = self._legacy_sanitizer(
                        tools,
                        unreadable_sources=self._legacy_unreadable_sources,
                    )
                    if sanitized:
                        out[name] = sanitized
                # Undeclared / Core build without legacy sanitizer: fail closed (omit tools).
                continue
            out[name] = list(tools)
        return out

    def get_tool_info(self, server_name: str, tool_name: str) -> Any:
        if server_name in self._hidden_servers:
            return None
        if server_name in ("dalton_research_all", "researchdata"):
            for tool in self.get_all_tools().get(server_name, ()):
                if getattr(tool, "name", None) == tool_name:
                    return tool
            return None
        return self._inner.get_tool_info(server_name, tool_name)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


async def filter_mcp_registry_for_caller(
    mcp_registry: Any,
    *,
    caller_tier: str | None = None,
    user_id: str | None = None,
) -> tuple[Any, bool]:
    """Return ``(effective_registry, was_filtered)`` for the current turn's caller tier.

    Internal/admin members (including on shared workspaces) receive the original
    ``mcp_registry`` unchanged with ``was_filtered=False``. External members receive
    a per-turn filtered view hiding external-unreadable servers and sanitizing
    ``dalton_research_all`` and legacy ``researchdata`` tool definitions, with
    ``was_filtered=True`` so callers rebuild the turn's ``tool_summary`` instead of
    reusing the holder's cached copy.
    """
    if mcp_registry is None or not is_dalton_enabled():
        return mcp_registry, False

    from src.dalton.sandbox_caller_identity import normalize_caller_tier, resolve_caller_tier

    if caller_tier is not None:
        tier = normalize_caller_tier(caller_tier)
    elif user_id is not None:
        tier = await resolve_caller_tier(user_id)
    else:
        return mcp_registry, False

    if tier in ("admin", "internal"):
        return mcp_registry, False

    overrides, fail_closed_all = await _load_backend_external_policy()
    catalog = await resolve_source_catalog_async()
    hidden_servers = set(
        get_external_unreadable_mcp_server_names(
            overrides=overrides,
            fail_closed_all=fail_closed_all,
            catalog=catalog,
        )
    )
    hidden_servers.update(_INTERNAL_ONLY_EXTERNAL_HIDDEN_MCP_SERVERS)
    declared_servers, declared_by_id = _declared_server_indexes(catalog)
    inner_cfg = getattr(mcp_registry, "config", None)
    for srv in getattr(getattr(inner_cfg, "mcp", None), "servers", ()) or ():
        if _is_undeclared_research_host_server_hidden(
            srv,
            declared_server_names=declared_servers,
            declared_by_id=declared_by_id,
            overrides=overrides,
            fail_closed_all=fail_closed_all,
        ):
            srv_name = getattr(srv, "name", "")
            if srv_name:
                hidden_servers.add(srv_name)

    unreadable_sources = get_external_unreadable_source_ids(
        overrides=overrides,
        fail_closed_all=fail_closed_all,
        catalog=catalog,
    )

    legacy_mod = _load_legacy_bridge_access_module()
    legacy_sanitizer = None
    legacy_unreadable_sources: frozenset[str] = unreadable_sources
    if legacy_mod is not None:
        legacy_unreadable_sources = legacy_mod.get_legacy_bridge_unreadable_source_ids(
            overrides=overrides,
            fail_closed_all=fail_closed_all,
            extra_unreadable_sources=unreadable_sources,
        )
        hidden_servers.update(
            legacy_mod.get_legacy_extra_hidden_mcp_servers(
                legacy_unreadable_sources=legacy_unreadable_sources
            )
        )
        legacy_sanitizer = getattr(legacy_mod, "sanitize_legacy_bridge_tools_for_external", None)

    has_legacy_server = "researchdata" in (getattr(mcp_registry, "connectors", None) or {})
    if (
        not hidden_servers
        and not unreadable_sources
        and not legacy_unreadable_sources
        and not has_legacy_server
    ):
        return mcp_registry, False
    return (
        _FilteredMCPRegistry(
            mcp_registry,
            hidden_servers=frozenset(hidden_servers),
            unreadable_sources=unreadable_sources,
            catalog=catalog,
            legacy_unreadable_sources=legacy_unreadable_sources,
            legacy_sanitizer=legacy_sanitizer,
        ),
        True,
    )
