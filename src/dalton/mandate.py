"""Effective odds hurdles ("mandate") for thesis underwriting.

Layers, later wins:
1. ``dalton.yaml`` ``mandate:`` (``DaltonMandateSettings``), shared by both profiles;
2. the team value saved by an administrator in ``deployment_settings`` under
   ``DALTON_UNDERWRITING_MANDATE`` (JSON object of overridden keys);
3. for a workspace owned by an external member only, that member's own value
   under ``DALTON_UNDERWRITING_MANDATE:user:<user_id>`` (external members'
   workspaces are not shared with the team).

Internal-member and company workspaces always use the team value. Writes reuse
``dalton_deployment_settings_meta`` revisions and the append-only
``dalton_deployment_settings_audit`` trail; a damaged saved row (undecryptable or
not a valid object) is simply overwritten or cleared by the next write.

``underwriting.hurdles`` is server-owned (``knowledge.ops.apply_hurdles_snapshot``):
only a thesis with no valid version yet snapshots these effective values; an
existing thesis keeps its saved snapshot for good, keys it lacks filled from
``dalton.yaml``. Changing the team value therefore affects new theses only.
An unreadable saved row or an unknown workspace-owner tier raises
:class:`MandateReadError` rather than falling back to defaults.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg.errors import ExternalRoutineInvocationException
from pydantic import ValidationError

from src.config.encryption import encryption_configured, get_encryption_key
from src.dalton.deployment_credentials.store import (
    DeploymentSettingConflictError,
    DeploymentSettingEncryptionUnavailableError,
    DeploymentSettingValidationError,
    _ADVISORY_LOCK_KEY,
    _col,
)
from src.dalton.settings import DaltonMandateSettings, get_dalton_mandate_settings
from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)

UNDERWRITING_MANDATE_SETTING_KEY = "DALTON_UNDERWRITING_MANDATE"
MANDATE_FIELDS: tuple[str, ...] = tuple(DaltonMandateSettings.model_fields)
_CACHE_TTL_S = 10.0
_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def user_mandate_setting_key(user_id: str) -> str:
    """Storage key for an external member's own mandate."""
    return f"{UNDERWRITING_MANDATE_SETTING_KEY}:user:{str(user_id).strip()}"


def invalidate_mandate_cache() -> None:
    _cache.clear()


class MandateReadError(RuntimeError):
    """A saved mandate row cannot be read, or the workspace owner's tier is unknown.

    Raised instead of falling back to defaults, so a thesis save fails (and can be
    retried) rather than snapshotting hurdles the team did not set.
    """


@dataclass(frozen=True)
class MandateSnapshot:
    revision: int
    overrides: dict[str, Any]
    updated_at: datetime | None = None


@dataclass(frozen=True)
class MandateWriteResult:
    revision: int
    changed: bool
    overrides: dict[str, Any]


def _parse_overrides(raw: Any, name: str) -> dict[str, Any]:
    """Decode, parse and bound-check a saved row; anything unusable raises ``MandateReadError``."""
    try:
        if isinstance(raw, memoryview):
            raw = raw.tobytes()
        if isinstance(raw, (bytes, bytearray)):
            raw = bytes(raw).decode("utf-8")
        parsed = json.loads(raw) if isinstance(raw, str) else None
    except (TypeError, ValueError) as exc:
        raise MandateReadError(f"Deployment setting {name} has invalid JSON") from exc
    if not isinstance(parsed, dict):
        raise MandateReadError(f"Deployment setting {name} is not a JSON object")
    overrides = {k: v for k, v in parsed.items() if k in MANDATE_FIELDS and v is not None}
    try:
        validated = DaltonMandateSettings.model_validate(overrides)
    except ValidationError as exc:
        raise MandateReadError(f"Deployment setting {name} has out-of-range values") from exc
    return {k: getattr(validated, k) for k in overrides}


def mandate_with_overrides(overrides: Mapping[str, Any]) -> DaltonMandateSettings:
    """``dalton.yaml`` defaults with ``overrides`` applied."""
    values: dict[str, Any] = get_dalton_mandate_settings().model_dump()
    values.update(overrides)
    return DaltonMandateSettings.model_validate(values)


def normalize_mandate_overrides(updates: Mapping[str, Any]) -> dict[str, Any]:
    """Validate overrides against ``DaltonMandateSettings``; ``None`` values mean "use default"."""
    if not isinstance(updates, Mapping):
        raise DeploymentSettingValidationError(
            [{"setting_name": UNDERWRITING_MANDATE_SETTING_KEY, "reason": "invalid_value"}]
        )
    unknown = [k for k in updates if k not in MANDATE_FIELDS]
    if unknown:
        raise DeploymentSettingValidationError(
            [{"setting_name": str(k), "reason": "unknown_setting"} for k in unknown]
        )
    overrides = {k: v for k, v in updates.items() if v is not None}
    try:
        validated = DaltonMandateSettings.model_validate(overrides)
    except ValidationError as exc:
        raise DeploymentSettingValidationError(
            [
                {"setting_name": str(err["loc"][0]) if err.get("loc") else "_", "reason": "invalid_value"}
                for err in exc.errors()
            ]
        ) from exc
    return {k: getattr(validated, k) for k in overrides}


async def read_mandate_overrides(name: str, *, conn: Any = None) -> MandateSnapshot:
    """Read one saved override row (team or per-user) and the settings revision."""

    async def _run(db_conn: Any) -> MandateSnapshot:
        async with db_conn.transaction():
            async with db_conn.cursor() as cur:
                await cur.execute(
                    "SELECT revision FROM dalton_deployment_settings_meta WHERE singleton = TRUE"
                )
                meta_row = await cur.fetchone()
                revision = int(_col(meta_row, 0, "revision")) if meta_row is not None else 0
                if not encryption_configured():
                    await cur.execute(
                        "SELECT 1 FROM deployment_settings WHERE name = %s", (name,)
                    )
                    if await cur.fetchone() is not None:
                        raise MandateReadError(
                            f"Encryption key unavailable while reading saved {name}"
                        )
                    return MandateSnapshot(revision=revision, overrides={})
                try:
                    async with db_conn.transaction():
                        await cur.execute(
                            "SELECT pgp_sym_decrypt(value, %s) AS plaintext, updated_at "
                            "FROM deployment_settings WHERE name = %s",
                            (get_encryption_key(), name),
                        )
                        row = await cur.fetchone()
                except ExternalRoutineInvocationException as exc:
                    raise MandateReadError(f"Deployment setting {name} failed decryption") from exc
                if row is None:
                    return MandateSnapshot(revision=revision, overrides={})
                updated_at = _col(row, 1, "updated_at")
                return MandateSnapshot(
                    revision=revision,
                    overrides=_parse_overrides(_col(row, 0, "plaintext"), name),
                    updated_at=updated_at if isinstance(updated_at, datetime) else None,
                )

    if conn is not None:
        return await _run(conn)
    async with get_db_connection() as owned:
        return await _run(owned)


async def _cached_overrides(name: str, *, conn: Any = None) -> dict[str, Any]:
    now = time.monotonic()
    hit = _cache.get(name)
    if hit is not None and now - hit[0] < _CACHE_TTL_S:
        return hit[1]
    overrides = (await read_mandate_overrides(name, conn=conn)).overrides
    _cache[name] = (now, overrides)
    return overrides


async def _external_workspace_owner(workspace_id: str, *, conn: Any = None) -> str | None:
    """Owner user id when the workspace belongs to an external member, else ``None``."""
    from src.dalton.access_tiers import classify_owner_tier
    from src.server.database import workspace as ws_db

    ws = await ws_db.get_workspace(workspace_id, conn=conn)
    owner = str((ws or {}).get("user_id") or "").strip()
    if not owner:
        return None
    tier = await classify_owner_tier(owner, conn=conn)
    if tier == "unknown":
        raise MandateReadError(f"Owner tier of workspace {workspace_id} is unknown")
    return owner if tier == "external" else None


async def get_effective_mandate(
    workspace_id: str | None = None,
    *,
    conn: Any = None,
) -> DaltonMandateSettings:
    """Return the hurdles in force for ``workspace_id`` (yaml -> team -> external member's own)."""
    overrides = dict(await _cached_overrides(UNDERWRITING_MANDATE_SETTING_KEY, conn=conn))
    if workspace_id:
        owner = await _external_workspace_owner(workspace_id, conn=conn)
        if owner:
            overrides.update(await _cached_overrides(user_mandate_setting_key(owner), conn=conn))
    return mandate_with_overrides(overrides)


async def _write_mandate_overrides(
    name: str,
    updates: Mapping[str, Any],
    *,
    expected_revision: int | None,
    actor_user_id: str,
    client_ip: str | None,
    conn: Any,
) -> MandateWriteResult:
    normalized = normalize_mandate_overrides(updates)
    if not encryption_configured():
        raise DeploymentSettingEncryptionUnavailableError()
    enc_key = get_encryption_key()

    async def _run(db_conn: Any) -> MandateWriteResult:
        async with db_conn.transaction():
            async with db_conn.cursor() as cur:
                await cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))", (_ADVISORY_LOCK_KEY,)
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
                if expected_revision is None or expected_revision != current_revision:
                    raise DeploymentSettingConflictError(
                        "revision_conflict",
                        setting_name=name,
                        current_revision=current_revision,
                    )
                try:
                    async with db_conn.transaction():
                        await cur.execute(
                            "SELECT pgp_sym_decrypt(value, %s) AS plaintext "
                            "FROM deployment_settings WHERE name = %s",
                            (enc_key, name),
                        )
                        existing_row = await cur.fetchone()
                except ExternalRoutineInvocationException:
                    existing_row = None
                    damaged = True  # undecryptable row: this write replaces or clears it
                else:
                    damaged = False
                had_row = damaged or existing_row is not None
                existing: dict[str, Any] | None = None if damaged else {}
                if existing_row is not None:
                    try:
                        existing = _parse_overrides(_col(existing_row, 0, "plaintext"), name)
                    except MandateReadError:
                        existing = None  # damaged row: this write replaces or clears it
                if had_row and existing == normalized:
                    return MandateWriteResult(current_revision, False, normalized)
                if not had_row and not normalized:
                    return MandateWriteResult(current_revision, False, normalized)

                if normalized:
                    await cur.execute(
                        """
                        INSERT INTO deployment_settings (name, value, updated_at)
                        VALUES (%s, pgp_sym_encrypt(%s, %s), NOW())
                        ON CONFLICT (name) DO UPDATE
                        SET value = EXCLUDED.value, updated_at = NOW()
                        """,
                        (name, json.dumps(normalized, sort_keys=True), enc_key),
                    )
                    action = "rotate" if had_row else "set"
                    fingerprint: str | None = ",".join(
                        f"{k}={v}" for k, v in sorted(normalized.items())
                    )
                else:
                    await cur.execute("DELETE FROM deployment_settings WHERE name = %s", (name,))
                    action = "clear"
                    fingerprint = None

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
                        name,
                        action,
                        "saved" if had_row else "unset",
                        fingerprint,
                        client_ip,
                    ),
                )
                return MandateWriteResult(new_revision, True, normalized)

    if conn is not None:
        result = await _run(conn)
    else:
        async with get_db_connection() as owned:
            result = await _run(owned)
    if result.changed:
        invalidate_mandate_cache()
    return result


async def write_team_mandate(
    updates: Mapping[str, Any],
    *,
    expected_revision: int | None,
    actor_user_id: str,
    client_ip: str | None = None,
    conn: Any = None,
) -> MandateWriteResult:
    """Replace the team overrides (admin only; ``None`` / missing keys fall back to ``dalton.yaml``)."""
    return await _write_mandate_overrides(
        UNDERWRITING_MANDATE_SETTING_KEY,
        updates,
        expected_revision=expected_revision,
        actor_user_id=actor_user_id,
        client_ip=client_ip,
        conn=conn,
    )


async def write_user_mandate(
    user_id: str,
    updates: Mapping[str, Any],
    *,
    expected_revision: int | None,
    actor_user_id: str,
    client_ip: str | None = None,
    conn: Any = None,
) -> MandateWriteResult:
    """Replace an external member's own overrides (used only for that member's workspaces)."""
    return await _write_mandate_overrides(
        user_mandate_setting_key(user_id),
        updates,
        expected_revision=expected_revision,
        actor_user_id=actor_user_id,
        client_ip=client_ip,
        conn=conn,
    )
