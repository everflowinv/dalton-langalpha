"""Dalton workspace sharing permissions (Web UI & Chief of Staff channels) and team workspace listing.

Active only when Dalton multi-user auth is enabled and the caller is
a team member in the database roster.

External members (``get_user_tier == 'external'``, roster-fixed) are fully
isolated: they see no colleague workspace on either channel, whatever the owner
shared. Their own workspaces are hidden from everyone else by default, admins
included; on the web channel the external owner's own ``web_access`` setting
decides whether internal members and admins see it, and an external-owned
workspace is never reachable from another member's Chief of Staff.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from typing import Any

from fastapi import HTTPException
from psycopg.rows import dict_row

from src.dalton.access_tiers import classify_owner_tier, get_user_tier, is_internal_tier
from src.dalton.auth import _verified_token_identity
from src.dalton.company_identity import is_company_system_user
from src.dalton.coverage.identity import is_historical_duplicate_workspace
from src.dalton.invites import (
    get_team_member_emails,
    is_team_member,
)
from src.dalton.settings import (
    get_dalton_settings,
    is_colleague_dispatch_enabled,
    is_dalton_local_auth_enabled,
    is_dalton_multiuser_auth_enabled,
    is_dalton_sharing_auth_enabled,
    is_dalton_supabase_auth_enabled as _default_is_dalton_supabase_auth_enabled,
)
from src.server.database import conversation as conv_db
from src.server.database import user as user_db
from src.server.database import workspace as ws_db
from src.server.database.home_workspace import (
    is_home_id,
    is_home_row,
    is_home_stand_in_id,
    is_home_stand_in_row,
    is_reserved_row,
)
from src.server.database.pool import get_db_connection
from src.server.utils import api as auth_api

is_dalton_supabase_auth_enabled = _default_is_dalton_supabase_auth_enabled


def _multiuser_auth_enabled() -> bool:
    """Return True when Dalton multi-user auth (`supabase` or `local`) is active."""
    if is_dalton_supabase_auth_enabled is not _default_is_dalton_supabase_auth_enabled:
        return bool(is_dalton_supabase_auth_enabled()) or is_dalton_local_auth_enabled()
    return is_dalton_multiuser_auth_enabled()


def _sharing_auth_enabled() -> bool:
    """Colleague workspace sharing gate: requires CapabilityId.COLLEAGUE_SHARING + sharing auth."""
    from src.dalton.capabilities import CapabilityId, has_capability

    if not has_capability(CapabilityId.COLLEAGUE_SHARING):
        return False
    if is_dalton_supabase_auth_enabled is not _default_is_dalton_supabase_auth_enabled:
        return bool(is_dalton_supabase_auth_enabled())
    return is_dalton_sharing_auth_enabled()


logger = logging.getLogger(__name__)

# Workspace config key a member-removal transfer sets on the member's former Home
# (``member_transfer_sql.transfer_member_data``): it stays private to its new
# owner on every colleague path, as Home is.
FORMER_HOME_KEY = "former_home"


def is_former_home_row(workspace: Mapping[str, Any] | None) -> bool:
    """Whether ``workspace`` is a member's former Home handed to an admin."""
    config = (workspace or {}).get("config")
    return isinstance(config, Mapping) and bool(config.get(FORMER_HOME_KEY))

VALID_ACCESS_LEVELS: frozenset[str] = frozenset({"rw", "ro", "hidden"})
VALID_CHANNELS: frozenset[str] = frozenset({"web", "cos"})
VALID_NEEDS: frozenset[str] = frozenset({"read", "write"})

DEFAULT_COS_ACCESS: str = "ro"
DEFAULT_WEB_ACCESS: str = "hidden"

# Tracking on an external member's workspace stays under the owner's control:
# other members, admins included, may read it but never change it.
EXTERNAL_OWNED_ADMIN_WRITE_FORBIDDEN_DETAIL = "外部成员工作区的跟踪设置只能由本人修改"

COLLEAGUE_ACCESS_REVOKED_CODE = "colleague_access_revoked"

# Dedup sets this around `require_workspace_access` after already verifying the
# caller is internal/admin, so a transient `get_user_tier` lookup failure
# default ('external') surfaces as 503 instead of a silent 404.
_raise_on_caller_tier_external: ContextVar[bool] = ContextVar(
    "_raise_on_caller_tier_external", default=False
)


class ColleagueAccessRevokedError(PermissionError):
    """Raised when a colleague's write access to a workspace has been revoked."""

    def __init__(
        self,
        message: str = "Workspace write access has been revoked by the owner.",
    ) -> None:
        super().__init__(message)
        self.code = COLLEAGUE_ACCESS_REVOKED_CODE
        self.message = message



class OwnerTierUnavailable(HTTPException):
    """404 to the caller, like any hidden workspace, when the owner's tier cannot be read.

    A distinct type so an internal caller holding a binding on record (personal coverage)
    can tell a failed lookup from a confirmed denial; HTTP clients still see a plain 404."""

    def __init__(self) -> None:
        super().__init__(status_code=404, detail="Workspace not found")


def _classify_owner_row_tier(owner_id: str | None, owner_email: Any) -> str:
    """Classify a workspace owner via the unified DB-backed ``classify_owner_tier_sync``."""
    from src.dalton.access_tiers import classify_owner_tier_sync

    return classify_owner_tier_sync(owner_id, owner_email)


def is_internal_team_owner(
    owner_id: str | None,
    owner_email: Any,
    *,
    local_internal_user_ids: set[str] | None = None,
) -> bool:
    """Return True when ``owner_id``/``owner_email`` belongs to the internal team.

    Shared by lock-free company dedup (Phase 1) and locked workspace-create
    recheck (Phase 2) so both apply the exact same internal-colleague rule:
    - In multi-user auth modes, delegates to ``_classify_owner_row_tier``
      (``dalton_user_roles`` ``admin`` / ``internal`` rows only — never
      ``dalton_members``, which also holds invited external members).
    - In local auth mode, when ``local_internal_user_ids`` is pre-loaded from
      ``dalton_user_roles`` on the active transaction cursor, classifies with
      that set and the same ``is_company_system_user`` exclusion so an async
      savepoint never opens a second connection; otherwise delegates to
      ``_classify_owner_row_tier``.
    """
    if local_internal_user_ids is not None:
        uid = str(owner_id or "").strip()
        if not uid or is_company_system_user(uid):
            return False
        return uid in local_internal_user_ids
    tier = _classify_owner_row_tier(owner_id, owner_email)
    return tier in ("admin", "internal")


def _display_name(name: str | None, email: str | None) -> str:
    """Resolve display name from user row name or email local-part."""
    cleaned_name = (name or "").strip()
    if cleaned_name:
        return cleaned_name
    cleaned_email = (email or "").strip()
    if "@" in cleaned_email:
        return cleaned_email.split("@", 1)[0]
    return cleaned_email or "Teammate"


def _normalize_access_level(value: Any, default: str) -> str:
    cleaned = str(value or "").strip().lower()
    if cleaned in VALID_ACCESS_LEVELS:
        return cleaned
    return default


def can_edit_workspace_sharing(
    workspace: Mapping[str, Any] | None,
    user_id: str | None,
) -> bool:
    """Return True when ``user_id`` is the workspace owner or a configured PM (and workspace is not Home)."""
    if not workspace:
        return False
    uid = (user_id or "").strip()
    if not uid:
        return False
    if (
        is_reserved_row(workspace)
        or bool(workspace.get("is_home"))
        or is_former_home_row(workspace)
        or workspace.get("status") in ("unbound", "deleted")
    ):
        return False
    owner_id = str(workspace.get("user_id") or "").strip()
    if is_company_system_user(uid) or is_company_system_user(owner_id):
        return False
    if owner_id and uid == owner_id:
        return True
    from src.dalton.access_tiers import is_admin_user_sync

    return is_admin_user_sync(uid, include_config_defaults=True)


async def get_workspace_sharing(
    workspace_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any]:
    """Fetch ``(cos_access, web_access, updated_by, updated_at)`` from ``dalton_workspace_sharing``.

    Missing row returns the default policy: ``cos_access='ro'``, ``web_access='hidden'``.
    """
    cleaned_ws = str(workspace_id or "").strip()
    default_row: dict[str, Any] = {
        "workspace_id": cleaned_ws,
        "cos_access": DEFAULT_COS_ACCESS,
        "web_access": DEFAULT_WEB_ACCESS,
        "updated_by": None,
        "updated_at": None,
    }
    if not cleaned_ws:
        return default_row

    try:
        async with get_db_connection(conn) as owned_conn:
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT workspace_id, cos_access, web_access, updated_by, updated_at
                    FROM dalton_workspace_sharing
                    WHERE workspace_id = %s
                    """,
                    (cleaned_ws,),
                )
                row = await cur.fetchone()
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "Failed to read dalton_workspace_sharing for workspace_id=%s: %s",
            cleaned_ws,
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail="Workspace sharing settings unavailable",
        ) from exc

    if not row:
        return default_row

    updated_at = row.get("updated_at")
    return {
        "workspace_id": str(row.get("workspace_id") or cleaned_ws),
        "cos_access": _normalize_access_level(
            row.get("cos_access"), DEFAULT_COS_ACCESS
        ),
        "web_access": _normalize_access_level(
            row.get("web_access"), DEFAULT_WEB_ACCESS
        ),
        "updated_by": row.get("updated_by"),
        "updated_at": (
            updated_at.isoformat()
            if hasattr(updated_at, "isoformat")
            else updated_at
        ),
    }


async def get_workspaces_sharing_batch(
    workspace_ids: Iterable[str],
    *,
    conn: Any = None,
) -> dict[str, dict[str, Any]]:
    """Batch-fetch ``dalton_workspace_sharing`` rows for multiple workspaces in one query.

    Missing rows default to ``cos_access=DEFAULT_COS_ACCESS`` and
    ``web_access=DEFAULT_WEB_ACCESS`` (identical to :func:`get_workspace_sharing`).
    """
    unique_ids = sorted({str(wid or "").strip() for wid in workspace_ids if str(wid or "").strip()})
    if not unique_ids:
        return {}

    result: dict[str, dict[str, Any]] = {
        wid: {
            "workspace_id": wid,
            "cos_access": DEFAULT_COS_ACCESS,
            "web_access": DEFAULT_WEB_ACCESS,
            "updated_by": None,
            "updated_at": None,
        }
        for wid in unique_ids
    }

    try:
        async with get_db_connection(conn) as owned_conn:
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT workspace_id::text AS workspace_id, cos_access, web_access, updated_by, updated_at
                    FROM dalton_workspace_sharing
                    WHERE workspace_id = ANY(%s::uuid[])
                    """,
                    (unique_ids,),
                )
                rows = await cur.fetchall()
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "Failed to batch-read dalton_workspace_sharing (%d workspaces): %s",
            len(unique_ids),
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail="Workspace sharing settings unavailable",
        ) from exc

    for row in rows or []:
        wid = str(row.get("workspace_id") or "").strip()
        if not wid:
            continue
        updated_at = row.get("updated_at")
        result[wid] = {
            "workspace_id": wid,
            "cos_access": _normalize_access_level(
                row.get("cos_access"), DEFAULT_COS_ACCESS
            ),
            "web_access": _normalize_access_level(
                row.get("web_access"), DEFAULT_WEB_ACCESS
            ),
            "updated_by": row.get("updated_by"),
            "updated_at": (
                updated_at.isoformat()
                if hasattr(updated_at, "isoformat")
                else updated_at
            ),
        }
    return result


async def upsert_workspace_sharing(
    workspace_id: str,
    *,
    cos_access: str | None = None,
    web_access: str | None = None,
    updated_by: str,
) -> dict[str, Any]:
    """Insert or partially update ``dalton_workspace_sharing`` for ``workspace_id``."""
    cleaned_ws = str(workspace_id or "").strip()
    if not cleaned_ws:
        raise HTTPException(status_code=400, detail="workspace_id is required")

    if cos_access is None and web_access is None:
        raise HTTPException(
            status_code=400,
            detail="At least one of cos_access or web_access must be provided",
        )

    cleaned_cos: str | None = None
    if cos_access is not None:
        cleaned_cos = str(cos_access).strip().lower()
        if cleaned_cos not in VALID_ACCESS_LEVELS:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid cos_access '{cos_access}'; must be one of rw, ro, hidden",
            )

    cleaned_web: str | None = None
    if web_access is not None:
        cleaned_web = str(web_access).strip().lower()
        if cleaned_web not in VALID_ACCESS_LEVELS:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid web_access '{web_access}'; must be one of rw, ro, hidden",
            )

    insert_cos = cleaned_cos if cleaned_cos is not None else DEFAULT_COS_ACCESS
    insert_web = cleaned_web if cleaned_web is not None else DEFAULT_WEB_ACCESS
    cleaned_updated_by = (updated_by or "").strip() or None

    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    WITH ins AS (
                        INSERT INTO dalton_workspace_sharing (
                            workspace_id, cos_access, web_access, updated_by, updated_at
                        )
                        VALUES (%s, %s, %s, %s, NOW())
                        ON CONFLICT (workspace_id) DO UPDATE SET
                            cos_access = COALESCE(%s, dalton_workspace_sharing.cos_access),
                            web_access = COALESCE(%s, dalton_workspace_sharing.web_access),
                            updated_by = EXCLUDED.updated_by,
                            updated_at = NOW()
                        RETURNING workspace_id, cos_access, web_access, updated_by, updated_at
                    ),
                    locked_ws AS (
                        SELECT w.workspace_id
                        FROM workspaces w
                        JOIN ins ON w.workspace_id = ins.workspace_id
                        FOR UPDATE
                    )
                    SELECT ins.workspace_id, ins.cos_access, ins.web_access, ins.updated_by, ins.updated_at
                    FROM ins
                    LEFT JOIN locked_ws ON TRUE
                    """,
                    (
                        cleaned_ws,
                        insert_cos,
                        insert_web,
                        cleaned_updated_by,
                        cleaned_cos,
                        cleaned_web,
                    ),
                )
                row = await cur.fetchone()

    if not row:
        return {
            "workspace_id": cleaned_ws,
            "cos_access": insert_cos,
            "web_access": insert_web,
            "updated_by": cleaned_updated_by,
            "updated_at": None,
        }

    updated_at = row.get("updated_at")
    return {
        "workspace_id": str(row.get("workspace_id") or cleaned_ws),
        "cos_access": _normalize_access_level(
            row.get("cos_access"), insert_cos
        ),
        "web_access": _normalize_access_level(
            row.get("web_access"), insert_web
        ),
        "updated_by": row.get("updated_by"),
        "updated_at": (
            updated_at.isoformat()
            if hasattr(updated_at, "isoformat")
            else updated_at
        ),
    }


async def get_user_cos_sharing(
    user_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any]:
    """Fetch user-level Chief of Staff sharing setting from ``dalton_user_sharing``.

    Defaults to ``cos_rw_enabled=True`` (``cos_access='rw'``) when no row exists.
    """
    cleaned_uid = str(user_id or "").strip()
    default_row: dict[str, Any] = {
        "user_id": cleaned_uid,
        "cos_rw_enabled": True,
        "cos_access": "rw",
        "updated_at": None,
    }
    if not cleaned_uid:
        return default_row

    try:
        async with get_db_connection(conn) as owned_conn:
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT user_id, cos_rw_enabled, updated_at
                    FROM dalton_user_sharing
                    WHERE user_id = %s
                    """,
                    (cleaned_uid,),
                )
                row = await cur.fetchone()
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "Failed to read dalton_user_sharing for user_id=%s: %s",
            cleaned_uid,
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail="User sharing settings unavailable",
        ) from exc

    if not row:
        return default_row

    cos_rw = bool(row.get("cos_rw_enabled", True))
    updated_at = row.get("updated_at")
    return {
        "user_id": str(row.get("user_id") or cleaned_uid),
        "cos_rw_enabled": cos_rw,
        "cos_access": "rw" if cos_rw else "hidden",
        "updated_at": (
            updated_at.isoformat()
            if hasattr(updated_at, "isoformat")
            else updated_at
        ),
    }


async def upsert_user_cos_sharing(
    user_id: str,
    *,
    cos_rw_enabled: bool,
    conn: Any = None,
) -> dict[str, Any]:
    """Upsert ``dalton_user_sharing`` while locking the user's workspaces ``FOR UPDATE``."""
    cleaned_uid = str(user_id or "").strip()
    if not cleaned_uid:
        raise HTTPException(status_code=400, detail="user_id is required")

    cos_rw = bool(cos_rw_enabled)
    async with get_db_connection(conn) as owned_conn:
        async with owned_conn.transaction():
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT workspace_id
                    FROM workspaces
                    WHERE user_id = %s
                      AND status != 'deleted'
                    ORDER BY created_at, workspace_id
                    FOR UPDATE
                    """,
                    (cleaned_uid,),
                )
                await cur.execute(
                    """
                    INSERT INTO dalton_user_sharing (
                        user_id, cos_rw_enabled, updated_at
                    )
                    VALUES (%s, %s, NOW())
                    ON CONFLICT (user_id) DO UPDATE SET
                        cos_rw_enabled = EXCLUDED.cos_rw_enabled,
                        updated_at = NOW()
                    RETURNING user_id, cos_rw_enabled, updated_at
                    """,
                    (cleaned_uid, cos_rw),
                )
                row = await cur.fetchone()

    if not row:
        return {
            "user_id": cleaned_uid,
            "cos_rw_enabled": cos_rw,
            "cos_access": "rw" if cos_rw else "hidden",
            "updated_at": None,
        }

    saved_rw = bool(row.get("cos_rw_enabled", cos_rw))
    updated_at = row.get("updated_at")
    return {
        "user_id": str(row.get("user_id") or cleaned_uid),
        "cos_rw_enabled": saved_rw,
        "cos_access": "rw" if saved_rw else "hidden",
        "updated_at": (
            updated_at.isoformat()
            if hasattr(updated_at, "isoformat")
            else updated_at
        ),
    }


def can_edit_workspace_settings(
    workspace: Mapping[str, Any] | None,
    user_id: str | None,
    *,
    owner_external: bool = False,
) -> bool:
    """Return True only when ``user_id`` is the internal workspace owner (and workspace is not Home)."""
    if not workspace or owner_external:
        return False
    uid = (user_id or "").strip()
    if not uid:
        return False
    if (
        is_reserved_row(workspace)
        or bool(workspace.get("is_home"))
        or workspace.get("status") in ("unbound", "deleted")
    ):
        return False
    owner_id = str(workspace.get("user_id") or "").strip()
    return bool(owner_id and uid == owner_id)


async def get_workspace_settings(
    workspace_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any]:
    """Fetch ``(team_memory_enabled, updated_by, updated_at)`` from ``dalton_workspace_settings``.

    Missing row returns the default policy: ``team_memory_enabled=False``.
    """
    cleaned_ws = str(workspace_id or "").strip()
    default_row: dict[str, Any] = {
        "workspace_id": cleaned_ws,
        "team_memory_enabled": False,
        "updated_by": None,
        "updated_at": None,
    }
    if not cleaned_ws:
        return default_row

    try:
        async with get_db_connection(conn) as owned_conn:
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT workspace_id, team_memory_enabled, updated_by, updated_at
                    FROM dalton_workspace_settings
                    WHERE workspace_id = %s
                    """,
                    (cleaned_ws,),
                )
                row = await cur.fetchone()
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "Failed to read dalton_workspace_settings for workspace_id=%s: %s",
            cleaned_ws,
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail="Workspace settings unavailable",
        ) from exc

    if not row:
        return default_row

    updated_at = row.get("updated_at")
    return {
        "workspace_id": str(row.get("workspace_id") or cleaned_ws),
        "team_memory_enabled": bool(row.get("team_memory_enabled", False)),
        "updated_by": row.get("updated_by"),
        "updated_at": (
            updated_at.isoformat()
            if hasattr(updated_at, "isoformat")
            else updated_at
        ),
    }


async def upsert_workspace_settings(
    workspace_id: str,
    *,
    team_memory_enabled: bool,
    updated_by: str,
    conn: Any = None,
) -> dict[str, Any]:
    """Insert or update ``dalton_workspace_settings`` for ``workspace_id``."""
    cleaned_ws = str(workspace_id or "").strip()
    if not cleaned_ws:
        raise HTTPException(status_code=400, detail="workspace_id is required")

    enabled = bool(team_memory_enabled)
    cleaned_updated_by = (updated_by or "").strip() or None

    async with get_db_connection(conn) as owned_conn:
        async with owned_conn.transaction():
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    WITH ins AS (
                        INSERT INTO dalton_workspace_settings (
                            workspace_id, team_memory_enabled, updated_by, updated_at
                        )
                        VALUES (%s, %s, %s, NOW())
                        ON CONFLICT (workspace_id) DO UPDATE SET
                            team_memory_enabled = EXCLUDED.team_memory_enabled,
                            updated_by = EXCLUDED.updated_by,
                            updated_at = NOW()
                        RETURNING workspace_id, team_memory_enabled, updated_by, updated_at
                    ),
                    locked_ws AS (
                        SELECT w.workspace_id
                        FROM workspaces w
                        JOIN ins ON w.workspace_id = ins.workspace_id
                        FOR UPDATE
                    )
                    SELECT ins.workspace_id, ins.team_memory_enabled, ins.updated_by, ins.updated_at
                    FROM ins
                    LEFT JOIN locked_ws ON TRUE
                    """,
                    (
                        cleaned_ws,
                        enabled,
                        cleaned_updated_by,
                    ),
                )
                row = await cur.fetchone()

    if not row:
        return {
            "workspace_id": cleaned_ws,
            "team_memory_enabled": enabled,
            "updated_by": cleaned_updated_by,
            "updated_at": None,
        }

    updated_at = row.get("updated_at")
    return {
        "workspace_id": str(row.get("workspace_id") or cleaned_ws),
        "team_memory_enabled": bool(row.get("team_memory_enabled", enabled)),
        "updated_by": row.get("updated_by"),
        "updated_at": (
            updated_at.isoformat()
            if hasattr(updated_at, "isoformat")
            else updated_at
        ),
    }


async def get_user_team_memory_settings(
    user_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any]:
    """Fetch user-level Home Team Memory setting from ``dalton_user_settings``.

    Defaults to ``home_team_memory_enabled=False`` when no row exists.
    """
    cleaned_uid = str(user_id or "").strip()
    default_row: dict[str, Any] = {
        "user_id": cleaned_uid,
        "home_team_memory_enabled": False,
        "updated_at": None,
    }
    if not cleaned_uid:
        return default_row

    try:
        async with get_db_connection(conn) as owned_conn:
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT user_id, home_team_memory_enabled, updated_at
                    FROM dalton_user_settings
                    WHERE user_id = %s
                    """,
                    (cleaned_uid,),
                )
                row = await cur.fetchone()
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "Failed to read dalton_user_settings for user_id=%s: %s",
            cleaned_uid,
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail="User settings unavailable",
        ) from exc

    if not row:
        return default_row

    enabled = bool(row.get("home_team_memory_enabled", False))
    updated_at = row.get("updated_at")
    return {
        "user_id": str(row.get("user_id") or cleaned_uid),
        "home_team_memory_enabled": enabled,
        "updated_at": (
            updated_at.isoformat()
            if hasattr(updated_at, "isoformat")
            else updated_at
        ),
    }


async def upsert_user_team_memory_settings(
    user_id: str,
    *,
    home_team_memory_enabled: bool,
    conn: Any = None,
) -> dict[str, Any]:
    """Upsert ``dalton_user_settings`` for ``user_id``."""
    cleaned_uid = str(user_id or "").strip()
    if not cleaned_uid:
        raise HTTPException(status_code=400, detail="user_id is required")

    enabled = bool(home_team_memory_enabled)
    async with get_db_connection(conn) as owned_conn:
        async with owned_conn.transaction():
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    INSERT INTO dalton_user_settings (
                        user_id, home_team_memory_enabled, updated_at
                    )
                    VALUES (%s, %s, NOW())
                    ON CONFLICT (user_id) DO UPDATE SET
                        home_team_memory_enabled = EXCLUDED.home_team_memory_enabled,
                        updated_at = NOW()
                    RETURNING user_id, home_team_memory_enabled, updated_at
                    """,
                    (cleaned_uid, enabled),
                )
                row = await cur.fetchone()

    if not row:
        return {
            "user_id": cleaned_uid,
            "home_team_memory_enabled": enabled,
            "updated_at": None,
        }

    saved = bool(row.get("home_team_memory_enabled", enabled))
    updated_at = row.get("updated_at")
    return {
        "user_id": str(row.get("user_id") or cleaned_uid),
        "home_team_memory_enabled": saved,
        "updated_at": (
            updated_at.isoformat()
            if hasattr(updated_at, "isoformat")
            else updated_at
        ),
    }


async def resolve_turn_team_memory_enabled(
    *,
    role: str,
    workspace_id: str | None = None,
    user_id: str | None = None,
    user_tier: str | None = None,
    conn: Any = None,
) -> bool:
    """Resolve whether Team Memory (``conversation_search``) is enabled for this turn.

    Reads directly from PostgreSQL once at turn start with no process-local cache:
    - Master switch ``settings.conversations.enabled`` must be True.
    - External members (``user_tier == 'external'``) always get False.
    - ``chief_of_staff`` (Home) turns read ``dalton_user_settings.home_team_memory_enabled`` for ``user_id``.
    - Workspace turns (including colleague-dispatch turns) read
      ``dalton_workspace_settings.team_memory_enabled`` for ``workspace_id``.
    - Missing row or DB unavailability fails closed to False.
    """
    from src.dalton.capabilities import CapabilityId, effective_capabilities

    settings = get_dalton_settings()
    if CapabilityId.CONVERSATION_ARCHIVE not in effective_capabilities(
        conversations_enabled=settings.conversations.enabled,
    ):
        return False
    if user_tier is not None and not is_internal_tier(user_tier):
        return False

    normalized_role = (role or "").strip().lower()
    try:
        if normalized_role == "chief_of_staff":
            cleaned_uid = str(user_id or "").strip()
            if not cleaned_uid:
                return False
            row = await get_user_team_memory_settings(cleaned_uid, conn=conn)
            return bool(row.get("home_team_memory_enabled", False))

        cleaned_ws = str(workspace_id or "").strip()
        if not cleaned_ws:
            return False
        row = await get_workspace_settings(cleaned_ws, conn=conn)
        return bool(row.get("team_memory_enabled", False))
    except Exception as exc:
        logger.debug(
            "Failed to resolve turn team_memory_enabled (role=%s, workspace_id=%s, user_id=%s): %s",
            normalized_role,
            workspace_id,
            user_id,
            exc,
        )
        return False


async def require_team_reader(user_id: str | None, *, conn: Any = None) -> str:
    """Verify caller is authenticated and a team member when Dalton multi-user auth is on.

    Raises:
        HTTPException(401): Missing or empty user_id.
        HTTPException(403): Caller is not a team member in PostgreSQL roster tables.
        HTTPException(503): Database unavailable while verifying membership.
    """
    uid = (user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")

    if is_dalton_local_auth_enabled():
        from src.dalton.access_tiers import check_team_member_status_live

        status = (
            await check_team_member_status_live(uid, conn=conn)
            if conn is not None
            else await check_team_member_status_live(uid)
        )
        if status == "active":
            return uid
        if status == "lookup_error":
            raise HTTPException(
                status_code=503, detail="Team reader verification unavailable"
            )
        raise HTTPException(status_code=403, detail="Forbidden")

    if not is_dalton_supabase_auth_enabled():
        return uid

    verified = _verified_token_identity.get()
    verified_email: str | None = None
    if verified is not None and verified[0] == uid:
        verified_email = (verified[1] or "").strip().lower() or None

    from src.dalton.access_tiers import check_team_member_status_live

    status = (
        await check_team_member_status_live(uid, email=verified_email, conn=conn)
        if conn is not None
        else await check_team_member_status_live(uid, email=verified_email)
    )
    if status == "active":
        return uid
    if status == "lookup_error":
        raise HTTPException(
            status_code=503, detail="Team reader verification unavailable"
        )
    if verified_email and (
        await is_team_member(verified_email, conn=conn)
        if conn is not None
        else await is_team_member(verified_email)
    ):
        return uid
    raise HTTPException(status_code=403, detail="Forbidden")


async def _is_home_stand_in_workspace(
    ws: dict[str, Any] | None,
    *,
    fetch_if_missing_config: bool,
    conn: Any = None,
) -> bool:
    """Return True if ``ws`` is a Home stand-in workspace.

    When a caller passes a partial workspace dict omitting ``config``, fetches
    the full row from the database instead of assuming it is not a stand-in.
    If the DB row no longer exists (``None``), raises HTTP 404 matching a
    missing workspace rather than authorizing with the stale caller dict.
    """
    if not ws:
        return False
    if is_home_stand_in_row(ws):
        return True
    if is_home_stand_in_id(ws.get("user_id"), ws.get("workspace_id")):
        return True
    if fetch_if_missing_config and "config" not in ws:
        ws_id_str = str(ws.get("workspace_id") or "").strip()
        if ws_id_str:
            try:
                fetched = (
                    await ws_db.get_workspace(ws_id_str, conn=conn)
                    if conn is not None
                    else await ws_db.get_workspace(ws_id_str)
                )
            except HTTPException:
                raise
            except Exception as exc:
                logger.error(
                    "Failed to fetch workspace %s for stand-in check: %s",
                    ws_id_str,
                    exc,
                )
                raise HTTPException(
                    status_code=503,
                    detail="Workspace access verification unavailable",
                ) from exc
            if fetched is None:
                raise HTTPException(status_code=404, detail="Workspace not found")
            if is_home_stand_in_row(fetched) or is_home_stand_in_id(
                fetched.get("user_id"), fetched.get("workspace_id")
            ):
                return True
    return False


async def _guard_thread_not_foreign_home_stand_in(
    thread_id: str,
    uid: str,
    *,
    workspace_id: str | dict[str, Any] | None = None,
    workspace_owner_id: str | None = None,
    meta: dict[str, Any] | None = None,
    conn: Any = None,
) -> None:
    """Refuse (404 Thread not found) if ``thread_id`` lives in another user's Home or Home stand-in workspace.

    Enforced before thread-initiator fast paths whether colleague sharing is
    enabled or disabled.
    """
    ws_owner = str(
        workspace_owner_id
        or (meta or {}).get("workspace_owner_id")
        or (
            workspace_id.get("user_id")
            if isinstance(workspace_id, dict)
            else ""
        )
        or ""
    ).strip()
    ws_ref = (
        workspace_id
        if workspace_id is not None
        else (meta or {}).get("workspace_id")
    )
    if ws_owner and ws_owner == uid:
        return
    if ws_ref is None or not ws_owner:
        if meta is None:
            meta = (
                await conv_db.get_thread_auth_meta(thread_id, conn=conn)
                if conn is not None
                else await conv_db.get_thread_auth_meta(thread_id)
            )
        if meta is None:
            raise HTTPException(status_code=404, detail="Thread not found")
        if ws_ref is None:
            ws_ref = meta.get("workspace_id")
        if not ws_owner:
            ws_owner = str(meta.get("workspace_owner_id") or "").strip()
    if ws_owner and ws_owner == uid:
        return
    ws_obj = await _resolve_thread_workspace_for_guard(
        ws_ref, conn=conn, include_deleted=True
    )
    ws_id_for_check = (
        str(ws_obj.get("workspace_id") or "")
        if ws_obj
        else (
            str(ws_ref.get("workspace_id") or "")
            if isinstance(ws_ref, dict)
            else str(ws_ref or "")
        )
    )
    ws_owner_for_check = str(
        (ws_obj.get("user_id") if ws_obj else None) or ws_owner or ""
    ).strip()
    if ws_owner_for_check != uid:
        if (ws_obj and is_home_stand_in_row(ws_obj)) or is_home_stand_in_id(
            ws_owner_for_check, ws_id_for_check
        ):
            raise HTTPException(status_code=404, detail="Thread not found")
        if (
            ws_obj
            and (is_home_row(ws_obj) or bool(ws_obj.get("is_home")))
        ) or is_home_id(ws_owner_for_check, ws_id_for_check):
            if _multiuser_auth_enabled():
                owner_tier = (
                    await classify_owner_tier(ws_owner_for_check, conn=conn)
                    if conn is not None
                    else await classify_owner_tier(ws_owner_for_check)
                )
                if owner_tier in ("external", "unknown"):
                    raise HTTPException(status_code=404, detail="Thread not found")
            raise HTTPException(status_code=403, detail="Forbidden")


async def _resolve_thread_workspace_for_guard(
    resolved_workspace_id: str | dict[str, Any] | None,
    *,
    conn: Any = None,
    include_deleted: bool = False,
) -> dict[str, Any] | None:
    """Load the full workspace row (with ``config``) for thread-access guards."""
    if isinstance(resolved_workspace_id, dict):
        if "config" in resolved_workspace_id:
            return resolved_workspace_id
        ws_id_str = str(resolved_workspace_id.get("workspace_id") or "").strip()
        if not ws_id_str:
            return resolved_workspace_id
    else:
        ws_id_str = str(resolved_workspace_id or "").strip()
        if not ws_id_str:
            return None
    kwargs: dict[str, Any] = {}
    if conn is not None:
        kwargs["conn"] = conn
    if include_deleted:
        kwargs["include_deleted"] = True
    try:
        return await ws_db.get_workspace(ws_id_str, **kwargs)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "Failed to fetch workspace %s for thread guard: %s",
            ws_id_str,
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail="Workspace access verification unavailable",
        ) from exc



async def batch_check_team_readers(
    user_ids: Iterable[str],
    *,
    conn: Any = None,
) -> set[str]:
    """Batch-verify which ``user_ids`` satisfy :func:`require_team_reader` in one query.

    Avoids per-owner N+1 user/membership queries when evaluating workspace write access
    across a list of coverage units.
    """
    unique_ids = sorted({str(u or "").strip() for u in user_ids if str(u or "").strip()})
    if not unique_ids:
        return set()

    if is_dalton_local_auth_enabled():
        from src.dalton.auth.roles import get_user_roles_batch

        roles = (
            await get_user_roles_batch(unique_ids, conn=conn)
            if conn is not None
            else await get_user_roles_batch(unique_ids)
        )
        return {uid for uid, role in roles.items() if role is not None}

    if not is_dalton_supabase_auth_enabled():
        return set(unique_ids)

    try:
        async with get_db_connection(conn) as owned_conn:
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT
                        u.user_id,
                        (r.user_id IS NOT NULL) AS has_role,
                        EXISTS (
                            SELECT 1 FROM dalton_members dm
                            WHERE LOWER(BTRIM(dm.email)) = LOWER(BTRIM(COALESCE(u.email, '')))
                              AND BTRIM(COALESCE(u.email, '')) <> ''
                        ) AS in_members
                    FROM users u
                    LEFT JOIN dalton_user_roles r ON r.user_id = u.user_id
                    WHERE u.user_id = ANY(%s::text[])
                    """,
                    (unique_ids,),
                )
                rows = await cur.fetchall()
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to batch-verify team readers (%d users): %s", len(unique_ids), exc)
        raise HTTPException(
            status_code=503, detail="Team reader verification unavailable"
        ) from exc

    valid: set[str] = set()
    for row in rows or []:
        uid = str(row.get("user_id") or "").strip()
        if uid and (bool(row.get("has_role")) or bool(row.get("in_members"))):
            valid.add(uid)
    return valid


async def require_workspace_access(
    workspace_id: str | dict[str, Any] | None,
    user_id: str | None,
    channel: str = "web",
    need: str = "read",
    *,
    workspace: dict[str, Any] | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Verify caller has ``need`` ('read' | 'write') access to workspace on ``channel`` ('web' | 'cos').

    - Owner always has full read/write access (including their own Home workspace).
    - When ``is_dalton_supabase_auth_enabled()`` is False, enforces strict owner check.
    - Non-owner team members:
      - Home or deleted/unbound workspaces -> HTTP 403.
      - ``hidden`` on ``channel`` -> HTTP 404 (does not leak existence).
      - ``ro`` on ``channel`` -> allows ``need='read'``, rejects ``need='write'`` with HTTP 403.
      - ``rw`` on ``channel`` -> allows both ``need='read'`` and ``need='write'``.
    - External-member isolation (roster-fixed tiers, checked before the
      Home/status checks, the owner membership check, and any sharing row):
      a non-owner external caller gets HTTP 404 on every colleague workspace;
      an external-owned workspace is HTTP 404 on the ``cos`` channel for every
      non-owner, and on ``web`` follows the owner's ``web_access`` like any
      other workspace (hidden by default, admins included); an unresolvable
      owner tier (``unknown``) is HTTP 404 for everyone.
    Owners keep full access regardless of their own tier.
    """
    cleaned_channel = str(channel or "web").strip().lower()
    if cleaned_channel not in VALID_CHANNELS:
        raise ValueError(f"Unsupported channel: {channel!r}")
    cleaned_need = str(need or "read").strip().lower()
    if cleaned_need not in VALID_NEEDS:
        raise ValueError(f"Unsupported need: {need!r}")

    uid = (user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")

    caller_passed_dict = False
    ws: dict[str, Any] | None
    if isinstance(workspace_id, dict):
        ws = workspace_id
        caller_passed_dict = True
    elif workspace is not None:
        ws = workspace
        caller_passed_dict = True
    elif workspace_id:
        ws_id_str = str(workspace_id).strip()
        if not ws_id_str or ws_id_str.lower() == "home":
            raise HTTPException(status_code=403, detail="Forbidden")
        try:
            ws = (
                await ws_db.get_workspace(ws_id_str, conn=conn)
                if conn is not None
                else await ws_db.get_workspace(ws_id_str)
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("Failed to fetch workspace %s: %s", ws_id_str, exc)
            raise HTTPException(
                status_code=503, detail="Workspace access verification unavailable"
            ) from exc
    else:
        ws = None

    if not ws:
        raise HTTPException(status_code=404, detail="Workspace not found")

    owner_id = str(ws.get("user_id") or "").strip()

    if not _sharing_auth_enabled():
        if owner_id != uid and await _is_home_stand_in_workspace(
            ws, fetch_if_missing_config=caller_passed_dict, conn=conn
        ):
            raise HTTPException(status_code=404, detail="Workspace not found")
        auth_api.require_workspace_owner(ws, user_id=uid)
        ws["_caller_web_access"] = "owner"
        ws["_caller_cos_access"] = "owner"
        return ws

    if not owner_id:
        raise HTTPException(status_code=403, detail="Forbidden")

    if conn is not None:
        await require_team_reader(uid, conn=conn)
    else:
        await require_team_reader(uid)

    if owner_id == uid:
        if ws.get("status") == "deleted":
            raise HTTPException(status_code=404, detail="Workspace not found")
        ws["_caller_web_access"] = "owner"
        ws["_caller_cos_access"] = "owner"
        return ws

    # External-member isolation, decided before anything else — the Home
    # 403, the owner membership check, the sharing row — so no caller state
    # or owner-tier failure can leak a colleague workspace's existence.
    caller_tier = (
        await get_user_tier(uid, conn=conn)
        if conn is not None
        else await get_user_tier(uid)
    )
    if caller_tier == "external":
        if _raise_on_caller_tier_external.get():
            raise HTTPException(
                status_code=503,
                detail="Caller tier verification unavailable",
            )
        raise HTTPException(status_code=404, detail="Workspace not found")
    if caller_tier == "company":
        raise HTTPException(status_code=403, detail="Forbidden")

    owner_tier = (
        await classify_owner_tier(owner_id, conn=conn)
        if conn is not None
        else await classify_owner_tier(owner_id)
    )
    if owner_tier == "unknown":
        raise OwnerTierUnavailable()
    if owner_tier == "company":
        raise HTTPException(status_code=403, detail="Forbidden")
    if owner_tier == "external":
        if (
            is_reserved_row(ws)
            or bool(ws.get("is_home"))
            or ws.get("status") in ("unbound", "deleted")
        ):
            raise HTTPException(status_code=404, detail="Workspace not found")
        if cleaned_channel == "cos":
            raise HTTPException(status_code=404, detail="Workspace not found")

    # Home stand-ins never leak existence to non-owners (in-memory check first;
    # any DB re-lookup for partial dicts missing ``config`` runs after the
    # ``hidden`` / ``ro`` checks below so existing 404/403 refusals do not turn
    # into 503 on lookup timeouts).
    if await _is_home_stand_in_workspace(
        ws, fetch_if_missing_config=False, conn=conn
    ):
        raise HTTPException(status_code=404, detail="Workspace not found")

    # Personal Home workspaces (a former Home included) and deleted/unbound
    # workspaces are never shared with colleagues.
    if (
        is_reserved_row(ws)
        or bool(ws.get("is_home"))
        or is_former_home_row(ws)
        or ws.get("status") in ("unbound", "deleted")
    ):
        raise HTTPException(status_code=403, detail="Forbidden")

    # Resource owner must also be an allowlisted team member.
    try:
        if conn is not None:
            await require_team_reader(owner_id, conn=conn)
        else:
            await require_team_reader(owner_id)
    except HTTPException:
        if owner_tier == "external":
            raise HTTPException(status_code=404, detail="Workspace not found")
        raise

    ws_id = str(ws.get("workspace_id") or "").strip()
    if cleaned_channel == "cos":
        if is_colleague_dispatch_enabled():
            user_sharing = await get_user_cos_sharing(owner_id, conn=conn)
            level = (
                "rw"
                if bool(user_sharing.get("cos_rw_enabled", True))
                else "hidden"
            )
        else:
            sharing = await get_workspace_sharing(ws_id, conn=conn)
            level = _normalize_access_level(
                sharing.get("cos_access"), DEFAULT_COS_ACCESS
            )
    else:
        sharing = await get_workspace_sharing(ws_id, conn=conn)
        level = _normalize_access_level(
            sharing.get("web_access"), DEFAULT_WEB_ACCESS
        )

    if level == "hidden":
        raise HTTPException(status_code=404, detail="Workspace not found")
    if level == "ro" and cleaned_need == "write":
        raise HTTPException(status_code=403, detail="Forbidden")

    if caller_passed_dict and "config" not in ws:
        if await _is_home_stand_in_workspace(
            ws, fetch_if_missing_config=True, conn=conn
        ):
            raise HTTPException(status_code=404, detail="Workspace not found")
        fetched = (
            await ws_db.get_workspace(ws_id, conn=conn)
            if conn is not None
            else await ws_db.get_workspace(ws_id)
        )
        if is_former_home_row(fetched):
            raise HTTPException(status_code=403, detail="Forbidden")

    ws[f"_caller_{cleaned_channel}_access"] = level
    return ws


verify_workspace_access = require_workspace_access


async def check_borrowed_thread_readable(
    thread_id: str,
    viewer: str,
    *,
    upstream_access: Any = None,
    conn: Any = None,
) -> bool:
    """Check whether ``viewer`` may read borrowed ancestor ``thread_id`` during replay.

    Reuses the same read-access rules as ordinary thread replay:
    - Outside Dalton multiuser auth: delegates directly to ``upstream_access`` (``thread_access``).
    - Under Dalton multiuser auth (``supabase`` / ``local``): upstream shared-workspace
      holders use ``upstream_access``; Dalton workspaces reuse
      ``require_thread_access(..., channel="web", need="read")`` (covering thread owner,
      workspace owner, and colleague read access).
    """
    from src.server.database.shared_workspaces import is_holder
    from src.server.services.shared_workspaces.access import (
        thread_access as default_thread_access,
    )

    access_fn = upstream_access if upstream_access is not None else default_thread_access
    if not _multiuser_auth_enabled():
        try:
            await (
                access_fn(thread_id, viewer, conn=conn)
                if conn is not None
                else access_fn(thread_id, viewer)
            )
        except HTTPException:
            return False
        return True

    meta = (
        await conv_db.get_thread_auth_meta(thread_id, conn=conn)
        if conn is not None
        else await conv_db.get_thread_auth_meta(thread_id)
    )
    if not meta:
        return False
    owner_id = str(meta.get("thread_user_id") or meta.get("user_id") or "").strip()
    ws_owner_id = str(meta.get("workspace_owner_id") or "").strip() or None
    if is_holder(owner_id) or (ws_owner_id and is_holder(ws_owner_id)):
        try:
            await (
                access_fn(thread_id, viewer, conn=conn)
                if conn is not None
                else access_fn(thread_id, viewer)
            )
        except HTTPException:
            return False
        return True

    try:
        await require_thread_access(
            thread_id,
            viewer,
            channel="web",
            need="read",
            conn=conn,
            owner_id=owner_id or None,
            workspace_owner_id=ws_owner_id,
            workspace_id=meta.get("workspace_id"),
        )
    except HTTPException:
        return False
    return True


async def require_thread_access(
    thread_id: str,
    user_id: str | None,
    channel: str = "web",
    need: str = "read",
    *,
    conn: Any = None,
    owner_id: str | None = None,
    workspace_owner_id: str | None = None,
    workspace_id: str | dict[str, Any] | None = None,
    is_tail_turn: bool = False,
) -> str:
    """Verify caller has ``need`` ('read' | 'write') access to ``thread_id`` on ``channel`` ('web' | 'cos').

    Distinguishes three actors:
    1. Thread owner A (`caller == thread_owner_id`): always allowed to read (even if B
       later sets workspace to `hidden` or soft-deletes it); write on a colleague's
       workspace checks workspace write access.
    2. Workspace owner B (`caller == workspace_owner_id != thread_owner_id`): allowed to
       read (`need='read'`), rejected on write (`need='write'`, 403).
    3. Other colleague C: allowed to read if workspace allows read on `channel`,
       rejected on write (`need='write'`, 403/404).
    """
    uid = (user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")

    cleaned_need = str(need or "read").strip().lower()
    if cleaned_need not in VALID_NEEDS:
        raise ValueError(f"Unsupported need: {need!r}")
    cleaned_channel = str(channel or "web").strip().lower()

    if not _multiuser_auth_enabled() and not _sharing_auth_enabled():
        if owner_id is not None:
            if owner_id != uid:
                raise HTTPException(status_code=403, detail="Forbidden")
            await _guard_thread_not_foreign_home_stand_in(
                thread_id,
                uid,
                workspace_id=workspace_id,
                workspace_owner_id=workspace_owner_id,
                conn=conn,
            )
            return owner_id
        await auth_api.require_thread_owner(thread_id, uid, conn=conn)
        await _guard_thread_not_foreign_home_stand_in(
            thread_id,
            uid,
            workspace_id=workspace_id,
            workspace_owner_id=workspace_owner_id,
            conn=conn,
        )
        return uid

    meta: dict[str, Any] | None = None
    resolved_workspace_id = workspace_id
    if resolved_workspace_id is None or owner_id is None or workspace_owner_id is None:
        meta = (
            await conv_db.get_thread_auth_meta(thread_id, conn=conn)
            if conn is not None
            else await conv_db.get_thread_auth_meta(thread_id)
        )
        if resolved_workspace_id is None:
            if not meta or not meta.get("workspace_id"):
                raise HTTPException(status_code=404, detail="Thread not found")
            resolved_workspace_id = meta["workspace_id"]

    thread_owner = str(
        owner_id
        or (meta or {}).get("thread_user_id")
        or (meta or {}).get("user_id")
        or ""
    ).strip()
    ws_owner = str(
        workspace_owner_id
        or (meta or {}).get("workspace_owner_id")
        or (
            resolved_workspace_id.get("user_id")
            if isinstance(resolved_workspace_id, dict)
            else ""
        )
        or ""
    ).strip()
    if not thread_owner:
        if meta is None:
            meta = (
                await conv_db.get_thread_auth_meta(thread_id, conn=conn)
                if conn is not None
                else await conv_db.get_thread_auth_meta(thread_id)
            )
        if not meta:
            raise HTTPException(status_code=404, detail="Thread not found")
        thread_owner = str(
            meta.get("thread_user_id") or meta.get("user_id") or ""
        ).strip()
        if not ws_owner:
            ws_owner = str(meta.get("workspace_owner_id") or "").strip()

    # Personal integration private thread gate (§4.4 item 3): non-owners always get 404
    # across both web and cos channels (read and write), even if workspace was later shared.
    if uid != thread_owner:
        from src.dalton.services.personal_integration_guard import (
            enforce_personal_thread_owner_only,
        )

        await enforce_personal_thread_owner_only(
            thread_id,
            uid,
            thread_owner=thread_owner,
            meta=meta,
            conn=conn,
        )

    if _multiuser_auth_enabled():
        if uid != thread_owner or (ws_owner and ws_owner != uid):
            caller_tier = (
                await get_user_tier(uid, conn=conn)
                if conn is not None
                else await get_user_tier(uid)
            )
            if caller_tier == "external":
                raise HTTPException(status_code=404, detail="Thread not found")

    if not _sharing_auth_enabled():
        if uid == thread_owner and (not ws_owner or ws_owner == uid):
            return thread_owner
        await _guard_thread_not_foreign_home_stand_in(
            thread_id,
            uid,
            workspace_id=resolved_workspace_id,
            workspace_owner_id=ws_owner,
            meta=meta,
            conn=conn,
        )
        raise HTTPException(status_code=403, detail="Forbidden")

    if conn is not None:
        await require_team_reader(uid, conn=conn)
    else:
        await require_team_reader(uid)

    is_colleague_thread = bool(
        thread_owner
        and ws_owner
        and thread_owner != ws_owner
        and _sharing_auth_enabled()
        and is_colleague_dispatch_enabled()
    )

    # 1. Colleague thread owner A (`uid == thread_owner != ws_owner`):
    #    Read access is exempt from workspace revocation/deletion only on the web channel;
    #    Chief of Staff ('cos') still requires workspace access on 'cos'.
    if is_colleague_thread and uid == thread_owner:
        if cleaned_need == "read" and cleaned_channel == "web":
            # Check workspace ownership and Home / stand-in status before the web
            # thread-initiator fast path, covering any pre-existing cross-user thread.
            await _guard_thread_not_foreign_home_stand_in(
                thread_id,
                uid,
                workspace_id=resolved_workspace_id,
                workspace_owner_id=ws_owner,
                meta=meta,
                conn=conn,
            )
            return thread_owner
        if is_tail_turn:
            ws_obj = await _resolve_thread_workspace_for_guard(
                resolved_workspace_id, conn=conn
            )
            if ws_obj and (
                is_home_stand_in_row(ws_obj)
                or is_home_stand_in_id(ws_obj.get("user_id"), ws_obj.get("workspace_id"))
            ):
                raise HTTPException(status_code=404, detail="Thread not found")
            if not ws_obj or is_reserved_row(ws_obj) or ws_obj.get("status") in ("unbound", "deleted"):
                raise HTTPException(status_code=403, detail="Forbidden")
            return thread_owner
        if cleaned_need == "read":
            try:
                await require_workspace_access(
                    resolved_workspace_id,
                    uid,
                    channel=channel,
                    need="read",
                    conn=conn,
                )
            except HTTPException as exc:
                if exc.status_code == 404:
                    raise HTTPException(status_code=404, detail="Thread not found") from exc
                raise
            return thread_owner
        try:
            await require_workspace_access(
                resolved_workspace_id,
                uid,
                channel=channel,
                need="write",
                conn=conn,
            )
        except HTTPException as exc:
            if exc.status_code not in (403, 404):
                raise
            ws_obj = await _resolve_thread_workspace_for_guard(
                resolved_workspace_id, conn=conn
            )
            if ws_obj and (
                is_home_stand_in_row(ws_obj)
                or is_home_stand_in_id(ws_obj.get("user_id"), ws_obj.get("workspace_id"))
            ):
                raise HTTPException(status_code=404, detail="Thread not found") from exc
            if not ws_obj or is_reserved_row(ws_obj) or ws_obj.get("status") in ("unbound", "deleted"):
                raise HTTPException(status_code=403, detail="Forbidden") from exc
            raise HTTPException(
                status_code=403,
                detail={
                    "code": COLLEAGUE_ACCESS_REVOKED_CODE,
                    "message": "工作区所有者已收回访问权限",
                },
            ) from exc
        return thread_owner

    # 2. Workspace owner B viewing a colleague's thread inside B's workspace
    if (
        ws_owner
        and uid == ws_owner
        and thread_owner
        and thread_owner != uid
    ):
        if cleaned_need == "read":
            return thread_owner
        raise HTTPException(
            status_code=403,
            detail="该对话由同事发起，工作区所有者仅可查看",
        )

    # 3. Other colleague C (or when ws_owner was not yet resolved)
    try:
        ws = await require_workspace_access(
            resolved_workspace_id,
            uid,
            channel=channel,
            need=cleaned_need,
            conn=conn,
        )
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(status_code=404, detail="Thread not found") from exc
        raise
    resolved_ws_owner = str(ws.get("user_id") or ws_owner or "").strip()
    resolved_thread_owner = thread_owner or resolved_ws_owner
    if not resolved_thread_owner:
        raise HTTPException(status_code=403, detail="Forbidden")

    if cleaned_need == "write" and uid != resolved_thread_owner:
        raise HTTPException(
            status_code=403,
            detail="该对话由同事发起，仅创建者可继续提问",
        )

    return resolved_thread_owner


async def require_workspace_reader(
    workspace_id: str | dict[str, Any] | None,
    user_id: str | None,
    *,
    workspace: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify caller can read the workspace on the web channel."""
    return await require_workspace_access(
        workspace_id,
        user_id,
        channel="web",
        need="read",
        workspace=workspace,
    )


async def require_thread_reader(
    thread_id: str,
    user_id: str | None,
    *,
    conn: Any = None,
    owner_id: str | None = None,
    workspace_owner_id: str | None = None,
    workspace_id: str | dict[str, Any] | None = None,
) -> str:
    """Verify caller can read the thread on the web channel."""
    return await require_thread_access(
        thread_id,
        user_id,
        channel="web",
        need="read",
        conn=conn,
        owner_id=owner_id,
        workspace_owner_id=workspace_owner_id,
        workspace_id=workspace_id,
    )


async def build_dispatched_by_meta(
    user_id: str,
    workspace_owner_id: str | None = None,
    *,
    channel: str,
    name: str | None = None,
    email: str | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Build ``metadata['dispatched_by']`` payload when ``user_id != workspace_owner_id``."""
    uid = str(user_id or "").strip()
    ws_owner = str(workspace_owner_id or "").strip()
    if not uid or (ws_owner and uid == ws_owner):
        return None
    resolved_name = name
    resolved_email = email
    if not resolved_name and not resolved_email:
        try:
            u_row = (
                await user_db.get_user(uid, conn=conn)
                if conn is not None
                else await user_db.get_user(uid)
            )
            if u_row:
                resolved_name = u_row.get("name")
                resolved_email = u_row.get("email")
        except Exception:
            pass
    cleaned_channel = "cos" if str(channel).strip().lower() == "cos" else "web"
    return {
        "user_id": uid,
        "name": _display_name(resolved_name, resolved_email),
        "email": (resolved_email or "").strip() or None,
        "channel": cleaned_channel,
    }


def _extract_report_source_info(report_source: Any) -> tuple[str | None, str | None]:
    """Return ``(kind, id)`` from a ``ReportSource`` model or dict."""
    if report_source is None:
        return None, None
    if isinstance(report_source, Mapping):
        kind = str(report_source.get("kind") or "").strip().lower() or None
        item_id = (
            str(
                report_source.get("command_id")
                or report_source.get("task_id")
                or report_source.get("id")
                or ""
            ).strip()
            or None
        )
        return kind, item_id
    kind = str(getattr(report_source, "kind", "") or "").strip().lower() or None
    item_id = (
        str(
            getattr(report_source, "command_id", None)
            or getattr(report_source, "task_id", None)
            or getattr(report_source, "id", None)
            or ""
        ).strip()
        or None
    )
    return kind, item_id


def _fallback_thread_channel(thread_metadata: Mapping[str, Any] | None) -> str:
    if isinstance(thread_metadata, Mapping):
        inner = thread_metadata.get("metadata")
        meta = inner if isinstance(inner, Mapping) else thread_metadata
        disp = meta.get("dispatched_by")
        if isinstance(disp, Mapping):
            ch = str(disp.get("channel") or "").strip().lower()
            if ch in ("cos", "web"):
                return ch
    return "web"


def _normalize_report_source_kind(kind: str | None) -> str | None:
    if not kind:
        return None
    cleaned = str(kind).strip().lower()
    if cleaned in ("command", "command_report"):
        return "command"
    if cleaned in ("task", "task_report_back", "subagent"):
        return "task"
    return cleaned or None


async def resolve_turn_origin_channel(
    conn_or_pool: Any = None,
    *,
    conn: Any = None,
    thread_id: str | None = None,
    request: Any = None,
    thread_meta: Mapping[str, Any] | None = None,
    thread_metadata: Mapping[str, Any] | None = None,
    is_internal: bool = False,
    is_dispatch: bool = False,
    is_internal_dispatch: bool = False,
    request_origin: Any = None,
    query_type: str | None = None,
    report_source: Any = None,
    report_source_kind: str | None = None,
    report_source_id: str | None = None,
    retry_of_run_id: str | None = None,
    retry_run_id: str | None = None,
    wakeup_id: str | None = None,
    is_resume: bool = False,
    explicit_channel: str | None = None,
    raise_on_error: bool = False,
) -> str:
    """Resolve effective ``origin_channel`` ('cos' | 'web') by inheriting from the parent run."""
    if explicit_channel in ("cos", "web"):
        return explicit_channel
    # Support positional thread_id when called as resolve_turn_origin_channel(thread_id, ...)
    if isinstance(conn_or_pool, str) and thread_id is None:
        thread_id = conn_or_pool
        conn_or_pool = None
    db_conn = conn if conn is not None else conn_or_pool

    eff_meta = thread_metadata if thread_metadata is not None else thread_meta
    eff_internal_dispatch = bool(is_internal_dispatch or is_internal or is_dispatch)
    if request is not None:
        if request_origin is None and eff_internal_dispatch:
            request_origin = (
                getattr(request, "origin_thread_meta", None)
                or getattr(request, "origin", None)
                or getattr(request, "origin_home_thread_id", None)
                or getattr(request, "origin_dispatch_gen", None)
            )
        if query_type is None:
            query_type = getattr(request, "query_type", None)
        if report_source is None:
            report_source = getattr(request, "report_source", None)
        if retry_of_run_id is None:
            retry_of_run_id = getattr(request, "retry_of_run_id", None)
        if wakeup_id is None:
            wakeup_id = getattr(request, "wakeup_id", None)
            if wakeup_id is None:
                wakeup_payload = getattr(request, "wakeup", None)
                if isinstance(wakeup_payload, Mapping):
                    wakeup_id = wakeup_payload.get("wakeup_id") or wakeup_payload.get(
                        "id"
                    )
                    if wakeup_id is None:
                        notices = wakeup_payload.get("notices")
                        if isinstance(notices, (list, tuple)) and notices:
                            first_notice = notices[0]
                            if isinstance(first_notice, Mapping):
                                wakeup_id = first_notice.get(
                                    "wakeup_id"
                                ) or first_notice.get("id")
                            elif hasattr(first_notice, "wakeup_id"):
                                wakeup_id = getattr(first_notice, "wakeup_id", None)
        if not is_resume and getattr(request, "hitl_response", None):
            is_resume = True

    eff_retry_id = retry_of_run_id or retry_run_id
    rs_kind, rs_id = _extract_report_source_info(report_source)
    if report_source_kind:
        rs_kind = _normalize_report_source_kind(report_source_kind)
    else:
        rs_kind = _normalize_report_source_kind(rs_kind)
    if report_source_id:
        rs_id = str(report_source_id).strip() or None
    qtype = str(query_type or "").strip().lower()

    # 1. Direct Chief of Staff dispatch (server-authenticated internal dispatch only;
    # client-supplied ChatRequest.origin on a web request is never trusted)
    if (
        eff_internal_dispatch
        and bool(request_origin)
        and rs_kind is None
        and not wakeup_id
        and qtype not in ("system", "wakeup")
    ):
        return "cos"

    tid = str(thread_id or "").strip()

    try:
        # 2. Background command completion notice -> inherit from command_runs.run_id
        if rs_kind == "command" and rs_id and tid:
            async with get_db_connection(db_conn) as owned_conn:
                async with owned_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        """
                        SELECT r.metadata->>'origin_channel' AS origin_channel,
                               ct.metadata->'dispatched_by'->>'channel' AS thread_channel
                        FROM command_runs cr
                        LEFT JOIN conversation_responses r
                          ON r.conversation_response_id = cr.run_id
                        LEFT JOIN conversation_threads ct
                          ON ct.conversation_thread_id = cr.conversation_thread_id
                        WHERE cr.command_id = %s
                          AND cr.conversation_thread_id = %s
                        LIMIT 1
                        """,
                        (rs_id, tid),
                    )
                    row = await cur.fetchone()
            if row:
                ch = str(row.get("origin_channel") or "").strip().lower()
                if ch in ("cos", "web"):
                    return ch
                tch = str(row.get("thread_channel") or "").strip().lower()
                if tch in ("cos", "web"):
                    return tch
            return _fallback_thread_channel(eff_meta)

        # 3. Subagent completion report-back -> inherit from subagent_runs.parent_run_id
        if rs_kind == "task" and rs_id and tid:
            async with get_db_connection(db_conn) as owned_conn:
                async with owned_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        """
                        SELECT r.metadata->>'origin_channel' AS origin_channel,
                               ct.metadata->'dispatched_by'->>'channel' AS thread_channel
                        FROM subagent_runs sr
                        LEFT JOIN conversation_responses r
                          ON r.conversation_response_id = sr.parent_run_id
                        LEFT JOIN conversation_threads ct
                          ON ct.conversation_thread_id = sr.thread_id
                        WHERE sr.thread_id = %s
                          AND sr.task_id = %s
                        ORDER BY sr.started_at DESC
                        LIMIT 1
                        """,
                        (tid, rs_id),
                    )
                    row = await cur.fetchone()
            if row:
                ch = str(row.get("origin_channel") or "").strip().lower()
                if ch in ("cos", "web"):
                    return ch
                tch = str(row.get("thread_channel") or "").strip().lower()
                if tch in ("cos", "web"):
                    return tch
            return _fallback_thread_channel(eff_meta)

        # 4. Retry (/retry) -> inherit from retry_of_run_id
        if eff_retry_id:
            async with get_db_connection(db_conn) as owned_conn:
                async with owned_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        """
                        SELECT r.metadata->>'origin_channel' AS origin_channel,
                               ct.metadata->'dispatched_by'->>'channel' AS thread_channel
                        FROM conversation_responses r
                        LEFT JOIN conversation_threads ct
                          ON ct.conversation_thread_id = r.conversation_thread_id
                        WHERE r.conversation_response_id = %s
                        LIMIT 1
                        """,
                        (str(eff_retry_id),),
                    )
                    row = await cur.fetchone()
            if row:
                ch = str(row.get("origin_channel") or "").strip().lower()
                if ch in ("cos", "web"):
                    return ch
                tch = str(row.get("thread_channel") or "").strip().lower()
                if tch in ("cos", "web"):
                    return tch
            return _fallback_thread_channel(eff_meta)

        # 5. Wakeup turn -> inherit from wakeups.created_by_run_id (or nearest preceding run)
        if wakeup_id:
            async with get_db_connection(db_conn) as owned_conn:
                async with owned_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        """
                        SELECT COALESCE(
                                   r.metadata->>'origin_channel',
                                   (
                                       SELECT r_prev.metadata->>'origin_channel'
                                       FROM conversation_responses r_prev
                                       WHERE r_prev.conversation_thread_id = w.conversation_thread_id
                                         AND r_prev.created_at <= w.created_at
                                       ORDER BY r_prev.turn_index DESC, r_prev.created_at DESC
                                       LIMIT 1
                                   )
                               ) AS origin_channel,
                               ct.metadata->'dispatched_by'->>'channel' AS thread_channel
                        FROM wakeups w
                        LEFT JOIN conversation_responses r
                          ON r.conversation_response_id = w.created_by_run_id
                        LEFT JOIN conversation_threads ct
                          ON ct.conversation_thread_id = w.conversation_thread_id
                        WHERE w.wakeup_id = %s
                        LIMIT 1
                        """,
                        (str(wakeup_id),),
                    )
                    row = await cur.fetchone()
            if row:
                ch = str(row.get("origin_channel") or "").strip().lower()
                if ch in ("cos", "web"):
                    return ch
                tch = str(row.get("thread_channel") or "").strip().lower()
                if tch in ("cos", "web"):
                    return tch
            return _fallback_thread_channel(eff_meta)

        # 6. Interrupt resume (awaiting_resume / resume_feedback) -> inherit from latest interrupted run
        if (is_resume or qtype == "resume_feedback") and tid:
            async with get_db_connection(db_conn) as owned_conn:
                async with owned_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        """
                        SELECT r.metadata->>'origin_channel' AS origin_channel,
                               ct.metadata->'dispatched_by'->>'channel' AS thread_channel
                        FROM conversation_responses r
                        LEFT JOIN conversation_threads ct
                          ON ct.conversation_thread_id = r.conversation_thread_id
                        WHERE r.conversation_thread_id = %s
                          AND r.status = 'interrupted'
                        ORDER BY r.turn_index DESC, r.created_at DESC
                        LIMIT 1
                        """,
                        (tid,),
                    )
                    row = await cur.fetchone()
            if row:
                ch = str(row.get("origin_channel") or "").strip().lower()
                if ch in ("cos", "web"):
                    return ch
                tch = str(row.get("thread_channel") or "").strip().lower()
                if tch in ("cos", "web"):
                    return tch
            return _fallback_thread_channel(eff_meta)
    except Exception as exc:
        if raise_on_error:
            raise
        logger.warning(
            "Failed to resolve parent run origin_channel for thread_id=%s: %s",
            tid,
            exc,
        )
        return _fallback_thread_channel(eff_meta)

    # 7. Ordinary web message (no parent run)
    return "web"


def _extract_notice_wakeup_id(notice: Any) -> str | None:
    if isinstance(notice, Mapping):
        val = notice.get("wakeup_id") or notice.get("id")
    else:
        val = getattr(notice, "wakeup_id", None) or getattr(notice, "id", None)
    return str(val).strip() if val else None


def _filter_wakeup_message_lines(
    request: Any, total_notices: int, kept_indices: list[int]
) -> None:
    """Strip revoked notice lines from ``request.messages[-1].content`` when it is a ``<wakeup>`` block."""
    messages = getattr(request, "messages", None)
    if not isinstance(messages, list) or not messages:
        return
    last_msg = messages[-1]
    content = (
        last_msg.get("content")
        if isinstance(last_msg, dict)
        else getattr(last_msg, "content", None)
    )
    if not isinstance(content, str) or "<wakeup>" not in content:
        return
    try:
        from src.tools.wakeups.wording import (
            WAKE_CLOSE,
            WAKE_NOTE,
            WAKE_OPEN,
            WAKE_QUIET_HINT,
            WAKE_REPLY_LANGUAGE,
            render_wake_block,
        )

        raw_lines = content.splitlines()
        if (
            len(raw_lines) >= 3 + total_notices
            and raw_lines[0] == WAKE_OPEN
            and raw_lines[1] == WAKE_NOTE
            and raw_lines[-1] == WAKE_CLOSE
        ):
            # A started turn's footer is quiet hint, then the reply-language
            # line (R4/21), then the close; the footer's length varies with
            # which of those are present.
            footer_lines = 1  # WAKE_CLOSE
            if len(raw_lines) >= 2 and raw_lines[-2] == WAKE_REPLY_LANGUAGE:
                footer_lines += 1
            started_turn = False
            if raw_lines[-1 - footer_lines] == WAKE_QUIET_HINT:
                footer_lines += 1
                started_turn = True
            body_end = -footer_lines if footer_lines > 1 else -1
            notice_lines = raw_lines[2:body_end]
            if len(notice_lines) == total_notices:
                kept_lines = [notice_lines[i] for i in kept_indices]
                new_content = render_wake_block(
                    kept_lines, started_turn=started_turn
                )
                if isinstance(last_msg, dict):
                    last_msg["content"] = new_content
                else:
                    last_msg.content = new_content
    except Exception:
        pass


async def terminate_revoked_wakeup(
    thread_id: str | None,
    wakeup_id: str | None,
) -> None:
    """Terminate a wakeup whose origin channel was revoked (`end_wakeup(..., 'disabled')`)."""
    tid = str(thread_id or "").strip()
    wid = str(wakeup_id or "").strip()
    if not tid or not wid:
        return
    from src.server.services.wakeups.cancel import end_wakeup

    try:
        await end_wakeup(tid, wid, "disabled")
    except RuntimeError as exc:
        if "Conversation database pool is not open" in str(exc):
            return
        raise


def extract_wakeup_notice_ids(request: Any) -> list[str]:
    """Return all wakeup IDs present in ``request.wakeup.notices``."""
    if request is None:
        return []
    wakeup_payload = getattr(request, "wakeup", None)
    if not isinstance(wakeup_payload, Mapping):
        return []
    notices = wakeup_payload.get("notices")
    if not isinstance(notices, (list, tuple)):
        return []
    wids: list[str] = []
    for notice in notices:
        wid = _extract_notice_wakeup_id(notice)
        if wid:
            wids.append(wid)
    return wids


async def is_wakeup_notice_revoked(
    *,
    thread_id: str | None,
    wakeup_id: str | None,
    user_id: str | None,
    wakeup_row: Mapping[str, Any] | None = None,
    conn: Any = None,
) -> bool:
    """Return True when ``wakeup_id`` belongs to a colleague thread whose origin channel write access has been revoked."""
    if not _sharing_auth_enabled():
        return False
    tid = str(thread_id or "").strip()
    wid = str(wakeup_id or "").strip()
    uid = str(user_id or "").strip()
    if not tid or not wid or not uid:
        return False

    from src.server.database import conversation as conv_db

    thread = await conv_db.get_thread_by_id(tid)
    if not isinstance(thread, Mapping):
        return False

    ws_id = str(thread.get("workspace_id") or "").strip()
    if not ws_id:
        return False
    thread_meta = (
        thread.get("metadata")
        if isinstance(thread.get("metadata"), Mapping)
        else None
    )
    dispatched_by = (
        thread_meta.get("dispatched_by")
        if isinstance(thread_meta, Mapping)
        and isinstance(thread_meta.get("dispatched_by"), Mapping)
        else None
    )

    ws = await ws_db.get_workspace(ws_id)

    ws_owner_id = str((ws or {}).get("user_id") or "").strip()
    is_colleague_thread = bool(
        (ws_owner_id and ws_owner_id != uid)
        or (ws is None and dispatched_by is not None)
    )
    if not is_colleague_thread:
        return False

    if not is_colleague_dispatch_enabled():
        return True

    ch = await resolve_turn_origin_channel(
        thread_id=tid,
        wakeup_id=wid,
        thread_meta=thread_meta,
        query_type="wakeup",
        conn=conn,
        raise_on_error=True,
    )
    try:
        await require_workspace_access(
            ws if isinstance(ws, dict) else ws_id,
            uid,
            channel=ch,
            need="write",
            workspace=ws if isinstance(ws, dict) else None,
            conn=conn,
        )
    except HTTPException as exc:
        if exc.status_code in (403, 404):
            return True
        raise
    except ColleagueAccessRevokedError:
        return True
    return False


async def end_revoked_wake_jobs(
    *,
    thread_id: str,
    jobs: list[dict[str, Any]],
    default_wakeup_id: str,
) -> None:
    """Terminate revoked wakeup notices among a wake claim's head and riders."""
    from src.server.database.wakeups import fire as fire_db
    from src.server.services.wakeups.cancel import end_wakeup

    ended_any = False
    for job in jobs:
        payload = job.get("payload") or {}
        wid = str(payload.get("wakeup_id") or "").strip()
        uid = str(payload.get("user_id") or "").strip()
        job_id = str(job.get("hook_outbox_id") or "").strip()
        if not wid:
            continue
        if job_id and not await fire_db.job_owed(job_id):
            ended_any = True
            continue
        try:
            revoked = await is_wakeup_notice_revoked(
                thread_id=thread_id,
                wakeup_id=wid,
                user_id=uid,
            )
        except RuntimeError as exc:
            if "Conversation database pool is not open" in str(exc):
                revoked = False
            else:
                raise
        if revoked:
            await end_wakeup(thread_id, wid, "disabled")
            ended_any = True
    if not ended_any and default_wakeup_id:
        await end_wakeup(thread_id, default_wakeup_id, "disabled")


async def filter_wakeup_notices_by_access(
    thread_id: str | None,
    user_id: str | None,
    workspace_id: str | dict[str, Any] | None,
    request: Any,
    *,
    thread_meta: Mapping[str, Any] | None = None,
    conn: Any = None,
) -> str | None:
    """Filter merged ``request.wakeup.notices`` by per-notice ``origin_channel`` write access.

    Inspects every notice in ``request.wakeup.notices``, resolves its
    ``origin_channel`` from ``wakeups.created_by_run_id``, and checks write
    access on that channel via ``require_workspace_access``. Terminates and
    removes revoked notices in-place from ``request.wakeup`` (and strips their
    corresponding lines from the ``<wakeup>`` user message when present). Raises
    ``ColleagueAccessRevokedError`` only when all notices in the batch are
    revoked. Returns the effective ``origin_channel`` of the first surviving
    notice, or ``None`` when ``request`` carries no wakeup notices.
    """
    if request is None:
        return None
    wakeup_payload = getattr(request, "wakeup", None)
    if not isinstance(wakeup_payload, Mapping):
        return None
    notices = wakeup_payload.get("notices")
    if not isinstance(notices, (list, tuple)) or not notices:
        return None

    kept_notices: list[Any] = []
    kept_indices: list[int] = []
    kept_channels: list[str] = []

    for idx, notice in enumerate(notices):
        notice_wid = _extract_notice_wakeup_id(notice)
        ch = await resolve_turn_origin_channel(
            thread_id=thread_id,
            wakeup_id=notice_wid,
            thread_meta=thread_meta,
            query_type="wakeup",
            conn=conn,
        )
        try:
            await require_workspace_access(
                workspace_id,
                user_id,
                channel=ch,
                need="write",
                workspace=workspace_id if isinstance(workspace_id, dict) else None,
                conn=conn,
            )
        except HTTPException as exc:
            if exc.status_code in (403, 404):
                await terminate_revoked_wakeup(thread_id, notice_wid)
                continue
            raise
        except ColleagueAccessRevokedError:
            await terminate_revoked_wakeup(thread_id, notice_wid)
            continue
        kept_notices.append(notice)
        kept_indices.append(idx)
        kept_channels.append(ch)

    if not kept_notices:
        raise ColleagueAccessRevokedError()

    if len(kept_notices) != len(notices):
        updated_wakeup = dict(wakeup_payload)
        updated_wakeup["notices"] = kept_notices
        try:
            request.wakeup = updated_wakeup
        except Exception:
            if isinstance(wakeup_payload, dict):
                wakeup_payload["notices"] = kept_notices
        _filter_wakeup_message_lines(request, len(notices), kept_indices)

    return kept_channels[0]


async def verify_locked_wakeup_notices(
    conn: Any,
    *,
    thread_id: str,
    turn_user_id: str,
    workspace: dict[str, Any],
    wakeup_notice_ids: list[str] | tuple[str, ...],
    thread_meta: Mapping[str, Any] | None = None,
) -> None:
    """Re-verify every wakeup notice's ``origin_channel`` inside START under ``FOR SHARE OF w``.

    If any notice in ``wakeup_notice_ids`` fails the write check under the lock,
    terminates every revoked notice via ``terminate_revoked_wakeup`` and raises
    ``ColleagueAccessRevokedError`` so the batch does not execute with a revoked
    notice while surviving notices remain pending for re-delivery.
    """
    revoked_wids: list[str] = []
    for raw_wid in wakeup_notice_ids:
        wid = str(raw_wid or "").strip()
        if not wid:
            continue
        ch = await resolve_turn_origin_channel(
            thread_id=thread_id,
            wakeup_id=wid,
            thread_meta=thread_meta,
            query_type="wakeup",
            conn=conn,
        )
        try:
            await require_workspace_access(
                dict(workspace),
                turn_user_id,
                channel=ch,
                need="write",
                workspace=dict(workspace),
                conn=conn,
            )
        except HTTPException as exc:
            if exc.status_code in (403, 404):
                revoked_wids.append(wid)
                continue
            raise
        except ColleagueAccessRevokedError:
            revoked_wids.append(wid)
            continue

    if revoked_wids:
        for wid in revoked_wids:
            await terminate_revoked_wakeup(thread_id, wid)
        raise ColleagueAccessRevokedError()


async def resolve_colleague_turn_admission(
    *,
    user_id: str,
    workspace_id: str | None,
    thread_id: str | None,
    request: Any,
    thread_meta: Mapping[str, Any] | None,
    is_existing_colleague_thread: bool,
    is_internal: bool,
    is_dispatch: bool,
    requested_workspace_fn: Any,
) -> tuple[dict[str, Any] | None, str, bool]:
    """Admit a turn's workspace, treating a turn as a tool-trimmed tail turn ONLY when normal write access was revoked."""
    origin_channel = "web"
    is_retry = bool(getattr(request, "retry_of_run_id", None))
    is_verified_retry_tail = False
    if is_existing_colleague_thread and is_retry:
        is_verified_retry_tail = await verify_server_tail_turn(
            thread_id=thread_id,
            request=request,
            is_internal=is_internal,
            is_dispatch=is_dispatch,
        )

    if is_existing_colleague_thread or is_dispatch or is_internal:
        filtered_wakeup_channel = (
            await filter_wakeup_notices_by_access(
                thread_id,
                user_id,
                workspace_id,
                request,
                thread_meta=thread_meta,
            )
            if is_existing_colleague_thread and not is_verified_retry_tail
            else None
        )
        origin_channel = (
            filtered_wakeup_channel
            if filtered_wakeup_channel is not None
            else await resolve_turn_origin_channel(
                thread_id=thread_id,
                request=request,
                thread_meta=thread_meta,
                is_internal=is_internal,
                is_dispatch=is_dispatch,
            )
        )

    if origin_channel != "web" or is_existing_colleague_thread:
        try:
            workspace = await requested_workspace_fn(
                user_id,
                workspace_id,
                channel=origin_channel,
                is_tail_turn=False,
                is_existing_colleague_thread=is_existing_colleague_thread,
            )
            return workspace, origin_channel, False
        except ColleagueAccessRevokedError:
            if is_existing_colleague_thread and (
                is_verified_retry_tail
                or await verify_server_tail_turn(
                    thread_id=thread_id,
                    request=request,
                    is_internal=is_internal,
                    is_dispatch=is_dispatch,
                )
            ):
                workspace = await requested_workspace_fn(
                    user_id,
                    workspace_id,
                    channel=origin_channel,
                    is_tail_turn=True,
                    is_existing_colleague_thread=True,
                )
                return workspace, origin_channel, True
            raise

    workspace = await requested_workspace_fn(user_id, workspace_id)
    return workspace, origin_channel, False


async def verify_server_tail_turn(
    conn_or_pool: Any = None,
    *,
    conn: Any = None,
    thread_id: str | None = None,
    request: Any = None,
    is_internal: bool = False,
    is_dispatch: bool = False,
    is_internal_dispatch: bool = False,
    query_type: str | None = None,
    report_source: Any = None,
    report_source_kind: str | None = None,
    report_source_id: str | None = None,
    retry_of_run_id: str | None = None,
    retry_run_id: str | None = None,
) -> bool:
    """Verify from Postgres ledger whether a request is one of the 3 allowed post-revocation tail turns:
    (1) background command completion notice (`command_runs.run_id`);
    (2) background subagent completion report-back (`subagent_runs.parent_run_id`);
    (3) resumable failure (`worker_lost` / `RESUMABLE`) `/retry` (`retry_of_run_id`).
    Never trusts client-supplied flags.
    """
    if isinstance(conn_or_pool, str) and thread_id is None:
        thread_id = conn_or_pool
        conn_or_pool = None
    db_conn = conn if conn is not None else conn_or_pool

    tid = str(thread_id or "").strip()
    if not tid:
        return False

    eff_internal_dispatch = bool(is_internal_dispatch or is_internal or is_dispatch)
    if request is not None:
        if query_type is None:
            query_type = getattr(request, "query_type", None)
        if report_source is None:
            report_source = getattr(request, "report_source", None)
        if retry_of_run_id is None:
            retry_of_run_id = getattr(request, "retry_of_run_id", None)

    eff_retry_id = retry_of_run_id or retry_run_id
    rs_kind, rs_id = _extract_report_source_info(report_source)
    if report_source_kind:
        rs_kind = _normalize_report_source_kind(report_source_kind)
        if rs_id is None and report_source_id:
            rs_id = str(report_source_id).strip() or None
        # When called directly with explicit report_source_kind + report_source_id in unit tests,
        # treat as internal system report unless explicitly overridden.
        if query_type is None:
            query_type = "system"
        if not is_internal_dispatch and not is_internal and not is_dispatch and request is None:
            eff_internal_dispatch = True
    else:
        rs_kind = _normalize_report_source_kind(rs_kind)
        if report_source_id:
            rs_id = str(report_source_id).strip() or None
        if rs_kind in ("command", "task") and rs_id and request is None:
            if query_type is None:
                query_type = "system"
            if not is_internal_dispatch and not is_internal and not is_dispatch:
                eff_internal_dispatch = True
    qtype = str(query_type or "").strip().lower()

    try:
        # (1) Background command completion notice
        if eff_internal_dispatch and qtype == "system" and rs_kind == "command" and rs_id:
            async with get_db_connection(db_conn) as owned_conn:
                async with owned_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        """
                        SELECT 1 AS ok
                        FROM command_runs cr
                        JOIN conversation_responses r
                          ON r.conversation_response_id = cr.run_id
                        WHERE cr.command_id = %s
                          AND cr.conversation_thread_id = %s
                          AND r.conversation_thread_id = %s
                          AND cr.result_delivered_at IS NULL
                          AND (
                              cr.status IN ('completed', 'failed')
                              OR (cr.status = 'stopped' AND cr.stopped_by = 'user')
                          )
                        LIMIT 1
                        """,
                        (rs_id, tid, tid),
                    )
                    row = await cur.fetchone()
            return bool(row)

        # (2) Background subagent completion report-back
        if eff_internal_dispatch and qtype == "system" and rs_kind == "task" and rs_id:
            async with get_db_connection(db_conn) as owned_conn:
                async with owned_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        """
                        SELECT 1 AS ok
                        FROM subagent_runs sr
                        JOIN conversation_responses r
                          ON r.conversation_response_id = sr.parent_run_id
                        WHERE sr.thread_id = %s
                          AND sr.task_id = %s
                          AND r.conversation_thread_id = %s
                          AND sr.result_delivered_at IS NULL
                          AND sr.status IN ('completed', 'error')
                        LIMIT 1
                        """,
                        (tid, rs_id, tid),
                    )
                    row = await cur.fetchone()
            return bool(row)

        # (3) Resumable failure /retry
        if eff_retry_id:
            from src.server.services.report_back.notify_turn import is_resumable_failure

            async with get_db_connection(db_conn) as owned_conn:
                async with owned_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        """
                        SELECT conversation_response_id, status, errors, metadata
                        FROM conversation_responses
                        WHERE conversation_thread_id = %s
                        ORDER BY turn_index DESC, created_at DESC
                        LIMIT 1
                        """,
                        (tid,),
                    )
                    row = await cur.fetchone()
            if not row:
                return False
            if str(row.get("conversation_response_id") or "") != str(eff_retry_id):
                return False
            if str(row.get("status") or "") != "error":
                return False
            meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
            errors = row.get("errors") or meta.get("errors")
            return bool(is_resumable_failure(errors))
    except Exception as exc:
        logger.warning(
            "Failed to verify server tail turn for thread_id=%s: %s",
            tid,
            exc,
        )
        return False

    return False


resolve_verified_tail_turn = verify_server_tail_turn


# DALTON-HOOK(coverage-units): accept optional snapshot connection for REPEATABLE READ readers.
async def list_team_workspaces(current_user_id: str, *, conn: Any = None) -> list[dict[str, Any]]:
    """Return colleagues' visible web workspaces grouped by user, excluding caller's own, Home, and hidden workspaces."""
    if not _sharing_auth_enabled():
        return []

    uid = (
        await require_team_reader(current_user_id, conn=conn)
        if conn is not None
        else await require_team_reader(current_user_id)
    )
    # Fully isolated environment: external members see no colleague workspace.
    caller_tier = (
        await get_user_tier(uid, conn=conn)
        if conn is not None
        else await get_user_tier(uid)
    )
    if caller_tier in ("external", "company"):
        return []
    allowed_emails = sorted(
        await get_team_member_emails(conn=conn)
        if conn is not None
        else await get_team_member_emails()
    )

    dispatch_enabled = is_colleague_dispatch_enabled()
    owner_tiers: dict[str, str] = {}
    async with get_db_connection(conn) as owned_conn:
        async with owned_conn.cursor(row_factory=dict_row) as cur:
            if dispatch_enabled:
                await cur.execute(
                    """
                    SELECT
                        w.workspace_id,
                        w.user_id,
                        w.name,
                        w.description,
                        w.status,
                        w.config,
                        w.created_at,
                        w.updated_at,
                        w.last_activity_at,
                        u.email AS owner_email,
                        u.name AS owner_name,
                        u.avatar_url AS owner_avatar_url,
                        COALESCE(s.web_access, 'hidden') AS web_access,
                        CASE
                            WHEN us.cos_rw_enabled IS FALSE THEN 'hidden'
                            ELSE 'rw'
                        END AS cos_access
                    FROM workspaces w
                    JOIN users u ON w.user_id = u.user_id
                    LEFT JOIN dalton_workspace_sharing s ON s.workspace_id = w.workspace_id
                    LEFT JOIN dalton_user_sharing us ON us.user_id = w.user_id
                    WHERE w.user_id <> %s
                      AND w.status <> 'deleted'
                      AND w.status <> 'unbound'
                      AND (
                          EXISTS (
                              SELECT 1 FROM dalton_user_roles dr
                              WHERE dr.user_id = w.user_id
                          )
                          OR LOWER(BTRIM(u.email)) = ANY(%s)
                          OR EXISTS (
                              SELECT 1 FROM dalton_members dm
                              WHERE LOWER(BTRIM(dm.email)) = LOWER(BTRIM(u.email))
                          )
                      )
                    ORDER BY
                        COALESCE(NULLIF(BTRIM(u.name), ''), LOWER(BTRIM(u.email))) ASC,
                        COALESCE(w.last_activity_at, w.updated_at) DESC,
                        w.updated_at DESC
                    """,
                    (uid, allowed_emails),
                )
            else:
                await cur.execute(
                    """
                    SELECT
                        w.workspace_id,
                        w.user_id,
                        w.name,
                        w.description,
                        w.status,
                        w.config,
                        w.created_at,
                        w.updated_at,
                        w.last_activity_at,
                        u.email AS owner_email,
                        u.name AS owner_name,
                        u.avatar_url AS owner_avatar_url,
                        COALESCE(s.web_access, 'hidden') AS web_access,
                        COALESCE(s.cos_access, 'ro') AS cos_access
                    FROM workspaces w
                    JOIN users u ON w.user_id = u.user_id
                    LEFT JOIN dalton_workspace_sharing s ON s.workspace_id = w.workspace_id
                    WHERE w.user_id <> %s
                      AND w.status <> 'deleted'
                      AND w.status <> 'unbound'
                      AND (
                          EXISTS (
                              SELECT 1 FROM dalton_user_roles dr
                              WHERE dr.user_id = w.user_id
                          )
                          OR LOWER(BTRIM(u.email)) = ANY(%s)
                          OR EXISTS (
                              SELECT 1 FROM dalton_members dm
                              WHERE LOWER(BTRIM(dm.email)) = LOWER(BTRIM(u.email))
                          )
                      )
                    ORDER BY
                        COALESCE(NULLIF(BTRIM(u.name), ''), LOWER(BTRIM(u.email))) ASC,
                        COALESCE(w.last_activity_at, w.updated_at) DESC,
                        w.updated_at DESC
                    """,
                    (uid, allowed_emails),
                )
            rows = [dict(r) for r in await cur.fetchall()]
        if _multiuser_auth_enabled() and rows:
            from src.dalton.access_tiers import classify_owner_tiers_batch

            owner_ids = [
                str(r["user_id"])
                for r in rows
                if not (
                    is_reserved_row(r) or bool(r.get("is_home")) or is_former_home_row(r)
                )
            ]
            owner_tiers = dict(
                await classify_owner_tiers_batch(owner_ids, conn=owned_conn)
            )

    grouped: dict[str, dict[str, Any]] = {}
    default_cos = "rw" if dispatch_enabled else DEFAULT_COS_ACCESS
    for row in rows:
        if is_reserved_row(row) or bool(row.get("is_home")) or is_former_home_row(row):
            continue
        owner_uid = str(row["user_id"])
        owner_tier = owner_tiers.get(owner_uid)
        if owner_tier is None:
            owner_tier = _classify_owner_row_tier(owner_uid, row.get("owner_email"))
            owner_tiers[owner_uid] = owner_tier
        if owner_tier in ("unknown", "company"):
            if owner_tier == "unknown":
                logger.warning(
                    "Skipping workspace row with unresolvable owner tier "
                    "(owner_user_id=%s, workspace_id=%s)",
                    owner_uid,
                    row.get("workspace_id"),
                )
            continue
        external_owned = owner_tier == "external"
        raw_web_access = row.get("web_access")
        web_access = _normalize_access_level(raw_web_access, DEFAULT_WEB_ACCESS)
        if web_access == "hidden":
            continue
        if external_owned:
            cos_access = "hidden"
        elif dispatch_enabled and row.get("cos_rw_enabled") is not None:
            cos_access = "rw" if bool(row.get("cos_rw_enabled")) else "hidden"
        else:
            cos_access = _normalize_access_level(row.get("cos_access"), default_cos)

        owner_email = str(row.get("owner_email") or "").strip()
        member_ok = (
            await is_team_member(owner_email, conn=conn)
            if conn is not None
            else await is_team_member(owner_email)
        )
        if not member_ok:
            continue
        owner_display = _display_name(row.get("owner_name"), owner_email)
        member = grouped.get(owner_uid)
        if member is None:
            member = {
                "user_id": owner_uid,
                "email": owner_email,
                "display_name": owner_display,
                "name": owner_display,
                "avatar_url": row.get("owner_avatar_url"),
                "workspaces": [],
            }
            grouped[owner_uid] = member

        updated_at = row.get("updated_at")
        last_activity_at = row.get("last_activity_at")
        created_at = row.get("created_at")
        from src.dalton.settings import is_coverage_units_enabled

        ws_entry: dict[str, Any] = {
            "workspace_id": str(row["workspace_id"]),
            "user_id": owner_uid,
            "owner_name": owner_display,
            "owner_email": owner_email,
            "name": row.get("name") or "Workspace",
            "description": row.get("description"),
            "status": row.get("status") or "stopped",
            "is_home": False,
            "web_access": web_access,
            "cos_access": cos_access,
            "access": web_access,
            "updated_at": (
                updated_at.isoformat()
                if hasattr(updated_at, "isoformat")
                else updated_at
            ),
            "last_activity_at": (
                last_activity_at.isoformat()
                if hasattr(last_activity_at, "isoformat")
                else last_activity_at
            ),
            "created_at": (
                created_at.isoformat()
                if hasattr(created_at, "isoformat")
                else created_at
            ),
        }
        if is_coverage_units_enabled():
            ws_entry["is_historical_duplicate"] = is_historical_duplicate_workspace(row)
        member["workspaces"].append(ws_entry)

    return list(grouped.values())


async def list_colleague_cos_workspaces(
    current_user_id: str,
) -> list[dict[str, Any]]:
    """Return colleagues' Chief of Staff visible workspaces (``cos_access`` in ``('ro', 'rw')``)."""
    if not _sharing_auth_enabled():
        return []

    try:
        uid = await require_team_reader(current_user_id)
    except HTTPException:
        return []

    # Fully isolated environment: external members see no colleague workspace.
    caller_tier = await get_user_tier(uid)
    if caller_tier in ("external", "company"):
        return []
    allowed_emails = sorted(await get_team_member_emails())

    dispatch_enabled = is_colleague_dispatch_enabled()
    owner_tiers: dict[str, str] = {}
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            if dispatch_enabled:
                await cur.execute(
                    """
                    SELECT
                        w.workspace_id,
                        w.user_id,
                        w.name,
                        w.description,
                        w.status,
                        w.config,
                        w.created_at,
                        w.updated_at,
                        w.last_activity_at,
                        u.email AS owner_email,
                        u.name AS owner_name,
                        CASE
                            WHEN us.cos_rw_enabled IS FALSE THEN 'hidden'
                            ELSE 'rw'
                        END AS cos_access,
                        COALESCE(s.web_access, 'hidden') AS web_access
                    FROM workspaces w
                    JOIN users u ON w.user_id = u.user_id
                    LEFT JOIN dalton_workspace_sharing s ON s.workspace_id = w.workspace_id
                    LEFT JOIN dalton_user_sharing us ON us.user_id = w.user_id
                    WHERE w.user_id <> %s
                      AND w.status <> 'deleted'
                      AND w.status <> 'unbound'
                      AND (
                          EXISTS (
                              SELECT 1 FROM dalton_user_roles dr
                              WHERE dr.user_id = w.user_id
                          )
                          OR LOWER(BTRIM(u.email)) = ANY(%s)
                          OR EXISTS (
                              SELECT 1 FROM dalton_members dm
                              WHERE LOWER(BTRIM(dm.email)) = LOWER(BTRIM(u.email))
                          )
                      )
                    ORDER BY
                        COALESCE(NULLIF(BTRIM(u.name), ''), LOWER(BTRIM(u.email))) ASC,
                        COALESCE(w.last_activity_at, w.updated_at) DESC,
                        w.updated_at DESC
                    """,
                    (uid, allowed_emails),
                )
            else:
                await cur.execute(
                    """
                    SELECT
                        w.workspace_id,
                        w.user_id,
                        w.name,
                        w.description,
                        w.status,
                        w.config,
                        w.created_at,
                        w.updated_at,
                        w.last_activity_at,
                        u.email AS owner_email,
                        u.name AS owner_name,
                        COALESCE(s.cos_access, 'ro') AS cos_access,
                        COALESCE(s.web_access, 'hidden') AS web_access
                    FROM workspaces w
                    JOIN users u ON w.user_id = u.user_id
                    LEFT JOIN dalton_workspace_sharing s ON s.workspace_id = w.workspace_id
                    WHERE w.user_id <> %s
                      AND w.status <> 'deleted'
                      AND w.status <> 'unbound'
                      AND (
                          EXISTS (
                              SELECT 1 FROM dalton_user_roles dr
                              WHERE dr.user_id = w.user_id
                          )
                          OR LOWER(BTRIM(u.email)) = ANY(%s)
                          OR EXISTS (
                              SELECT 1 FROM dalton_members dm
                              WHERE LOWER(BTRIM(dm.email)) = LOWER(BTRIM(u.email))
                          )
                      )
                    ORDER BY
                        COALESCE(NULLIF(BTRIM(u.name), ''), LOWER(BTRIM(u.email))) ASC,
                        COALESCE(w.last_activity_at, w.updated_at) DESC,
                        w.updated_at DESC
                    """,
                    (uid, allowed_emails),
                )
            rows = [dict(r) for r in await cur.fetchall()]
        if _multiuser_auth_enabled() and rows:
            from src.dalton.access_tiers import classify_owner_tiers_batch

            owner_ids = [
                str(r["user_id"])
                for r in rows
                if not (
                    is_reserved_row(r) or bool(r.get("is_home")) or is_former_home_row(r)
                )
            ]
            owner_tiers = dict(
                await classify_owner_tiers_batch(owner_ids, conn=conn)
            )

    items: list[dict[str, Any]] = []
    # An external-owned workspace never appears in another member's Chief of
    # Staff list, whatever its sharing row says. In local mode owner tiers are
    # batch-loaded above via one async query; in Supabase mode classified from
    # the joined email (no per-owner lookup).
    default_cos = "rw" if dispatch_enabled else DEFAULT_COS_ACCESS
    for row in rows:
        if is_reserved_row(row) or bool(row.get("is_home")) or is_former_home_row(row):
            continue
        owner_uid = str(row["user_id"])
        owner_tier = owner_tiers.get(owner_uid)
        if owner_tier is None:
            owner_tier = _classify_owner_row_tier(owner_uid, row.get("owner_email"))
            owner_tiers[owner_uid] = owner_tier
        if owner_tier in ("unknown", "company"):
            if owner_tier == "unknown":
                logger.warning(
                    "Skipping colleague CoS workspace row with unresolvable owner "
                    "tier (owner_user_id=%s, workspace_id=%s)",
                    owner_uid,
                    row.get("workspace_id"),
                )
            continue
        external_owned = owner_tier == "external"
        if external_owned:
            continue
        cos_access = _normalize_access_level(
            row.get("cos_access"), default_cos
        )
        if cos_access == "hidden":
            continue
        web_access = _normalize_access_level(
            row.get("web_access"), DEFAULT_WEB_ACCESS
        )
        owner_email = str(row.get("owner_email") or "").strip()
        owner_display = _display_name(row.get("owner_name"), owner_email)
        updated_at = row.get("updated_at")
        last_activity_at = row.get("last_activity_at")
        created_at = row.get("created_at")
        items.append(
            {
                "workspace_id": str(row["workspace_id"]),
                "user_id": owner_uid,
                "owner_name": owner_display,
                "owner_email": owner_email,
                "name": row.get("name") or "Workspace",
                "description": row.get("description"),
                "status": row.get("status") or "stopped",
                "is_home": False,
                "access": cos_access,
                "cos_access": cos_access,
                "web_access": web_access,
                "read_only": cos_access != "rw",
                "updated_at": (
                    updated_at.isoformat()
                    if hasattr(updated_at, "isoformat")
                    else updated_at
                ),
                "last_activity_at": (
                    last_activity_at.isoformat()
                    if hasattr(last_activity_at, "isoformat")
                    else last_activity_at
                ),
                "created_at": (
                    created_at.isoformat()
                    if hasattr(created_at, "isoformat")
                    else created_at
                ),
            }
        )

    return items
