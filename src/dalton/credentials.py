"""Team-shared model credential resolution and admin guard (`DALTON-HOOK(team-credentials)`).

All multi-user auth modes (``supabase`` and ``local``) read ``dalton_credential_holder``
and ``dalton_user_roles`` from PostgreSQL:
- ``get_team_credential_holder_id(_async)`` retains an in-process last-known-good
  ``_last_good: tuple[bool, str | None]`` (updated on every successful DB read; never
  cleared by invalidation broadcasts). On transient DB failure with an existing LKG,
  logs a warning and returns LKG. On cold-start DB failure with no LKG, raises HTTP 503
  for credential-dependent requests, while status-only profile reads (``/users/me``)
  use non-throwing :func:`try_resolve_credential_holder_id`.
- While ``dalton_roster_import_state.holder_sealed`` is ``FALSE`` in ``supabase`` mode
  and ``dalton_credential_holder`` has no row (``PM[0]`` has not yet landed in ``users``),
  falls back to ``DALTON_PM_USER_IDS[0]`` (removed in Step 4).
- Administrator write guards (``resolve_credential_write_holder``, ``is_catalog_admin(_async)``,
  ``is_credential_admin``) always query live PostgreSQL fail-closed (HTTP 503 on DB failure).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Mapping
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, NoReturn

from fastapi import HTTPException
from psycopg.rows import dict_row

from src.dalton.settings import (
    get_configured_pm_user_ids as _settings_configured_pm_user_ids,
    get_dalton_config,
    is_dalton_auth_enabled,
    is_dalton_supabase_auth_enabled,
)

logger = logging.getLogger(__name__)

_holder_lkg_lock = threading.RLock()
_last_good: tuple[bool, str | None] = (False, None)

TEAM_CREDENTIAL_DISCONNECT_FORBIDDEN_DETAIL = "团队共用凭据只能由管理员断开"
TEAM_CREDENTIAL_WRITE_FORBIDDEN_DETAIL = "团队共用凭据只能由管理员设置"
TEAM_CREDENTIAL_BASE_URL_FORBIDDEN_DETAIL = "团队共用密钥的地址只能由凭据持有人修改"
TEAM_CATALOG_ADMIN_FORBIDDEN_DETAIL = "团队模型目录只能由管理员修改"
TEAM_CREDENTIAL_DB_UNAVAILABLE_DETAIL = (
    "Database unavailable while verifying team credential permissions"
)
TEAM_SHARED_KEY_ENDPOINT_REFUSED_TYPE = "base_url_blocked"
_TEAM_SETTINGS_LINK = {"url": "/settings?tab=model", "label": "Open Settings"}
_ROUTING_HEADER_CONTAINER_KEYS = (
    "default_headers",
    "additional_headers",
    "extra_headers",
)


def invalidate_local_credential_cache() -> None:
    """No-op hook retained for callers; broadcasts trigger re-read without clearing LKG (§3.2 #2)."""
    return None


def reset_credential_caches_for_test() -> None:
    """Clear in-process credential-holder LKG (tests only)."""
    global _last_good
    with _holder_lkg_lock:
        _last_good = (False, None)


def _record_holder_lkg(holder_id: str | None) -> str | None:
    global _last_good
    with _holder_lkg_lock:
        _last_good = (True, holder_id)
    return holder_id


def _get_holder_lkg() -> tuple[bool, str | None]:
    with _holder_lkg_lock:
        return _last_good


def _fetch_local_holder_id_sync() -> str | None:
    """Read singleton ``dalton_credential_holder.holder_user_id`` directly from PostgreSQL.

    In ``supabase`` mode, when no row exists and ``holder_sealed`` is ``FALSE`` (``PM[0]``
    has not landed in ``users`` yet), falls back to ``DALTON_PM_USER_IDS[0]``.
    Raises HTTP 503 on DB failure.
    """
    try:
        import psycopg

        from src.server.database.pool import get_db_connection_string

        with psycopg.connect(get_db_connection_string(), connect_timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT holder_user_id FROM dalton_credential_holder WHERE singleton_id = 1"
                )
                row = cur.fetchone()
                if row and row[0] and str(row[0]).strip():
                    return str(row[0]).strip()
                if is_dalton_supabase_auth_enabled():
                    cur.execute(
                        "SELECT holder_sealed FROM dalton_roster_import_state WHERE singleton_id = 1"
                    )
                    st = cur.fetchone()
                    holder_sealed = bool(st[0]) if st and st[0] is not None else False
                    if not holder_sealed:
                        pm_ids = get_configured_pm_user_ids()
                        if pm_ids:
                            return pm_ids[0]
        return None
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning(
            "Failed to read dalton_credential_holder (fail-closed 503): %s",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503, detail=TEAM_CREDENTIAL_DB_UNAVAILABLE_DETAIL
        ) from exc


def _fetch_local_is_admin_sync(user_id: str) -> bool:
    """Check whether ``user_id`` has ``tier = 'admin'`` directly in ``dalton_user_roles``.

    Raises HTTP 503 on database failure (fail-closed, never falls back to cached roles).
    """
    uid = str(user_id or "").strip()
    if not uid:
        return False
    try:
        import psycopg

        from src.server.database.pool import get_db_connection_string

        with psycopg.connect(get_db_connection_string(), connect_timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT tier FROM dalton_user_roles WHERE user_id = %s",
                    (uid,),
                )
                row = cur.fetchone()
        return bool(row and str(row[0] or "").strip().lower() == "admin")
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning(
            "Failed to verify admin role in dalton_user_roles (fail-closed 503): %s",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503, detail=TEAM_CREDENTIAL_DB_UNAVAILABLE_DETAIL
        ) from exc


async def get_team_credential_holder_id_async(
    *,
    conn: Any = None,
    use_lkg: bool = True,
) -> str | None:
    """Async lookup for the team credential holder with LKG fallback; raises 503 on cold-start DB error."""
    cfg = get_dalton_config()
    if not cfg.enabled or cfg.credentials.sharing != "team":
        return None
    if not is_dalton_auth_enabled():
        return None
    from src.dalton.auth.roles import get_credential_holder_id, get_roster_import_state

    try:
        holder = await get_credential_holder_id(conn=conn)
        if not holder and is_dalton_supabase_auth_enabled():
            st = await get_roster_import_state(conn=conn)
            holder_sealed = bool((st or {}).get("holder_sealed"))
            if not holder_sealed:
                pm_ids = get_configured_pm_user_ids()
                if pm_ids:
                    holder = pm_ids[0]
        return _record_holder_lkg(holder)
    except HTTPException as exc:
        if use_lkg and exc.status_code == 503:
            has_lkg, lkg_val = _get_holder_lkg()
            if has_lkg:
                logger.warning(
                    "Async read of dalton_credential_holder returned 503; returning last-known-good holder"
                )
                return lkg_val
        raise
    except Exception as exc:
        if use_lkg:
            has_lkg, lkg_val = _get_holder_lkg()
            if has_lkg:
                logger.warning(
                    "Async read of dalton_credential_holder failed (%s); returning last-known-good holder",
                    type(exc).__name__,
                )
                return lkg_val
        logger.warning(
            "Async read of dalton_credential_holder failed (fail-closed 503): %s",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503, detail=TEAM_CREDENTIAL_DB_UNAVAILABLE_DETAIL
        ) from exc


@asynccontextmanager
async def credential_write_tx(db: Any, *, external_conn: Any = None) -> AsyncIterator[Any]:
    """Ensure team credential writes run inside a DB transaction under multi-user auth."""
    if external_conn is None and is_dalton_auth_enabled():
        async with db.transaction():
            yield db
        return
    yield db


async def resolve_credential_write_holder(
    actor_user_id: str,
    *,
    conn: Any,
    for_disconnect: bool = False,
    require_holder: bool = False,
) -> str:
    """Pin team credential holder AND authorize ``actor_user_id`` inside the write transaction.

    Runs live ``FOR SHARE`` checks against ``dalton_credential_holder`` and
    ``dalton_user_roles`` in both ``local`` and ``supabase`` multi-user auth modes.
    """
    if not actor_user_id:
        return actor_user_id
    if not is_dalton_auth_enabled():
        holder_id = credential_user_id(actor_user_id)
        if require_holder and holder_id != actor_user_id:
            raise HTTPException(
                status_code=403,
                detail=TEAM_CREDENTIAL_BASE_URL_FORBIDDEN_DETAIL,
            )
        return holder_id

    cfg = get_dalton_config()
    if not cfg.enabled or cfg.credentials.sharing != "team":
        return actor_user_id

    uid = str(actor_user_id).strip()
    try:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT holder_user_id FROM dalton_credential_holder "
                "WHERE singleton_id = 1 FOR SHARE"
            )
            holder_row = await cur.fetchone()
            holder_id = (
                str(holder_row["holder_user_id"]).strip()
                if holder_row and holder_row.get("holder_user_id")
                else ""
            )
            if not holder_id and is_dalton_supabase_auth_enabled():
                await cur.execute(
                    "SELECT holder_sealed FROM dalton_roster_import_state WHERE singleton_id = 1"
                )
                st = await cur.fetchone()
                holder_sealed = bool((st or {}).get("holder_sealed"))
                if not holder_sealed:
                    pm_ids = get_configured_pm_user_ids()
                    if pm_ids:
                        holder_id = pm_ids[0]
            if not holder_id:
                return actor_user_id

            await cur.execute(
                "SELECT tier FROM dalton_user_roles WHERE user_id = %s FOR SHARE",
                (uid,),
            )
            role_row = await cur.fetchone()
            tier = str((role_row or {}).get("tier") or "").strip().lower()
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning(
            "Transactional team credential authorization failed (fail-closed 503): %s",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503, detail=TEAM_CREDENTIAL_DB_UNAVAILABLE_DETAIL
        ) from exc

    if tier != "admin":
        raise HTTPException(
            status_code=403,
            detail=(
                TEAM_CREDENTIAL_DISCONNECT_FORBIDDEN_DETAIL
                if for_disconnect
                else TEAM_CREDENTIAL_WRITE_FORBIDDEN_DETAIL
            ),
        )
    if require_holder and holder_id and uid != holder_id:
        raise HTTPException(
            status_code=403,
            detail=TEAM_CREDENTIAL_BASE_URL_FORBIDDEN_DETAIL,
        )
    return holder_id or actor_user_id


def get_configured_pm_user_ids() -> list[str]:
    """Return explicitly configured PM user IDs from `DALTON_PM_USER_IDS` (unsealed fallback / import only)."""
    return [
        str(u).strip()
        for u in (_settings_configured_pm_user_ids() or [])
        if str(u).strip()
    ]


def get_team_credential_holder_id(*, use_lkg: bool = True) -> str | None:
    """Return the single team credential holder user_id when sharing is active, else None.

    Reads ``dalton_credential_holder`` from PostgreSQL in both ``local`` and ``supabase``
    auth modes, updating in-process ``_last_good`` on every successful read. On transient
    DB failure when ``use_lkg=True`` and an LKG exists, logs a warning and returns LKG;
    on cold-start DB failure (or ``use_lkg=False``), raises HTTP 503.
    """
    cfg = get_dalton_config()
    if not cfg.enabled or cfg.credentials.sharing != "team":
        return None
    if not is_dalton_auth_enabled():
        return None
    try:
        holder = _fetch_local_holder_id_sync()
        return _record_holder_lkg(holder)
    except HTTPException as exc:
        if use_lkg and exc.status_code == 503:
            has_lkg, lkg_val = _get_holder_lkg()
            if has_lkg:
                logger.warning(
                    "Sync read of dalton_credential_holder returned 503; returning last-known-good holder"
                )
                return lkg_val
        raise
    except Exception as exc:
        if use_lkg:
            has_lkg, lkg_val = _get_holder_lkg()
            if has_lkg:
                logger.warning(
                    "Sync read of dalton_credential_holder failed (%s); returning last-known-good holder",
                    type(exc).__name__,
                )
                return lkg_val
        logger.warning(
            "Sync read of dalton_credential_holder failed (fail-closed 503): %s",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503, detail=TEAM_CREDENTIAL_DB_UNAVAILABLE_DETAIL
        ) from exc


def is_team_credential_sharing_enabled() -> bool:
    """Return True when team credential sharing is active."""
    return get_team_credential_holder_id() is not None


def credential_user_id(user_id: str) -> str:
    """Resolve `user_id` to the team credential holder when sharing is enabled.

    Returns `user_id` unchanged when sharing is off, when `user_id` is empty,
    or when `user_id` is already the holder.
    """
    if not user_id:
        return user_id
    holder_id = get_team_credential_holder_id()
    if not holder_id or user_id == holder_id:
        return user_id
    return holder_id


def try_resolve_credential_holder_id(user_id: str) -> tuple[str, bool]:
    """Non-throwing credential holder lookup for status-display profile reads (sync).

    Returns ``(effective_user_id, credential_status_unavailable)``. When a fresh worker
    cannot confirm the team credential holder on cold start (HTTP 503 / DB error with no
    LKG), falls back to ``(user_id, True)`` so profile reads still return HTTP 200 with
    ``credential_status_unavailable=True`` instead of failing the page load.
    """
    if not user_id:
        return user_id, False
    try:
        return credential_user_id(user_id), False
    except HTTPException as exc:
        if exc.status_code == 503:
            logger.warning(
                "Cold-start credential holder unavailable for profile read (user_id=%s); "
                "degrading with credential_status_unavailable=True",
                str(user_id)[:8],
            )
            return user_id, True
        raise
    except Exception as exc:
        logger.warning(
            "Credential holder lookup error on profile read (user_id=%s, %s); "
            "degrading with credential_status_unavailable=True",
            str(user_id)[:8],
            type(exc).__name__,
        )
        return user_id, True


async def try_resolve_credential_holder_id_async(
    user_id: str,
    *,
    conn: Any = None,
) -> tuple[str, bool]:
    """Async non-throwing credential holder lookup for profile reads (``/users/me``).

    Uses the async DB pool via :func:`get_team_credential_holder_id_async` so async
    request handlers never open a synchronous psycopg connection on the event loop.
    Returns ``(effective_user_id, credential_status_unavailable)``; on cold-start DB
    failure (HTTP 503 / exception with no LKG) falls back to ``(user_id, True)``.
    """
    if not user_id:
        return user_id, False
    try:
        holder_id = await get_team_credential_holder_id_async(conn=conn)
    except HTTPException as exc:
        if exc.status_code == 503:
            logger.warning(
                "Cold-start credential holder unavailable for async profile read (user_id=%s); "
                "degrading with credential_status_unavailable=True",
                str(user_id)[:8],
            )
            return user_id, True
        raise
    except Exception as exc:
        logger.warning(
            "Credential holder async lookup error on profile read (user_id=%s, %s); "
            "degrading with credential_status_unavailable=True",
            str(user_id)[:8],
            type(exc).__name__,
        )
        return user_id, True
    if not holder_id or user_id == holder_id:
        return user_id, False
    return holder_id, False


def is_credential_admin(user_id: str) -> bool:
    """Return True if `user_id` may disconnect or write team-shared credentials.

    Write guard: always queries live PostgreSQL state (no LKG) and raises HTTP 503
    on DB errors (fail-closed).
    """
    if get_team_credential_holder_id(use_lkg=False) is None:
        return True
    if not user_id:
        return False
    if is_dalton_auth_enabled():
        return _fetch_local_is_admin_sync(user_id)
    return False


def require_credential_admin(user_id: str) -> None:
    """Raise HTTP 403 if team credential sharing is active and `user_id` is not an admin."""
    if not is_credential_admin(user_id):
        raise HTTPException(
            status_code=403,
            detail=TEAM_CREDENTIAL_DISCONNECT_FORBIDDEN_DETAIL,
        )


def require_credential_write_admin(user_id: str) -> None:
    """Raise HTTP 403 if `user_id` may not write the shared credentials."""
    if not is_credential_admin(user_id):
        raise HTTPException(
            status_code=403,
            detail=TEAM_CREDENTIAL_WRITE_FORBIDDEN_DETAIL,
        )


def require_credential_holder(user_id: str) -> None:
    """Raise HTTP 403 if team credential sharing is active and `user_id` is not the holder."""
    holder_id = get_team_credential_holder_id(use_lkg=False)
    if holder_id and str(user_id or "").strip() != holder_id:
        raise HTTPException(
            status_code=403,
            detail=TEAM_CREDENTIAL_BASE_URL_FORBIDDEN_DETAIL,
        )


def is_catalog_admin(user_id: str | None) -> bool:
    """Unified 3-auth-mode catalog admin predicate (§3.1 #1).

    - ``local`` & ``supabase`` auth modes: live PG check on ``dalton_user_roles.tier == 'admin'``
      (raises HTTP 503 on DB error, fail-closed).
    - ``oss`` loopback trial mode: authenticated non-empty user that is not
      ``COMPANY_SYSTEM_USER_ID`` is the local owner and treated as ``admin``.
    """
    from src.dalton.company_identity import is_company_system_user
    from src.dalton.settings import get_dalton_auth_mode

    uid = str(user_id or "").strip()
    if not uid or is_company_system_user(uid):
        return False
    mode = get_dalton_auth_mode()
    if mode in ("local", "supabase") or is_dalton_auth_enabled():
        return _fetch_local_is_admin_sync(uid)
    return mode == "oss"


async def is_catalog_admin_async(user_id: str | None, *, conn: Any = None) -> bool:
    """Async counterpart of :func:`is_catalog_admin` (live DB check, fail-closed 503 on DB error)."""
    from src.dalton.company_identity import is_company_system_user
    from src.dalton.settings import get_dalton_auth_mode

    uid = str(user_id or "").strip()
    if not uid or is_company_system_user(uid):
        return False
    mode = get_dalton_auth_mode()
    if mode in ("local", "supabase") or is_dalton_auth_enabled():
        from src.dalton.auth.roles import get_user_role

        try:
            return await get_user_role(uid, conn=conn) == "admin"
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning(
                "Async catalog admin role lookup failed (fail-closed 503): %s",
                type(exc).__name__,
            )
            raise HTTPException(
                status_code=503, detail=TEAM_CREDENTIAL_DB_UNAVAILABLE_DETAIL
            ) from exc
    return mode == "oss"


def require_catalog_admin(user_id: str | None) -> None:
    """Raise HTTP 403 when ``user_id`` is not authorized to administer the team model catalog."""
    if not is_catalog_admin(user_id):
        raise HTTPException(
            status_code=403,
            detail=TEAM_CATALOG_ADMIN_FORBIDDEN_DETAIL,
        )


async def require_catalog_admin_async(user_id: str | None, *, conn: Any = None) -> None:
    """Async guard raising HTTP 403 when ``user_id`` cannot administer the team model catalog."""
    if not await is_catalog_admin_async(user_id, conn=conn):
        raise HTTPException(
            status_code=403,
            detail=TEAM_CATALOG_ADMIN_FORBIDDEN_DETAIL,
        )


def is_base_url_blocked_exception(exc: BaseException) -> bool:
    """Return True when ``exc`` is a 400 HTTPException with ``detail['type'] == 'base_url_blocked'``."""
    return (
        isinstance(exc, HTTPException)
        and exc.status_code == 400
        and isinstance(exc.detail, dict)
        and exc.detail.get("type") == TEAM_SHARED_KEY_ENDPOINT_REFUSED_TYPE
    )


def uses_shared_team_credential(user_id: str | None) -> bool:
    """Return True when ``user_id`` resolves to another user's team-shared credential.

    Returns False when team sharing is off, ``user_id`` is empty/None, or
    ``user_id`` is the credential holder itself.
    """
    if not user_id:
        return False
    return credential_user_id(user_id) != user_id


def find_disallowed_routing_param_keys(params: Any) -> list[str]:
    """Return sorted endpoint/connection/vertex parameter keys present in ``params``.

    Covers ``ENDPOINT_PARAM_KEYS``, ``CONNECTION_PARAM_KEYS``, and
    ``VERTEX_PARAM_KEYS`` at both top-level and inside ``model_kwargs``.
    """
    from src.server.services.llm.egress import routing_params

    return sorted(routing_params(params))


def is_disallowed_routing_header(name: str) -> bool:
    """Return True for HTTP header names that can alter request routing."""
    low = str(name or "").strip().lower()
    if not low:
        return False
    return low in {"host", ":authority"} or "host" in low or "forward" in low


def find_disallowed_routing_header_keys(params: Any) -> list[str]:
    """Return sorted routing-altering header paths under ``default_headers``/``additional_headers``/``extra_headers``."""
    from src.llms.llm import param_levels

    bad: set[str] = set()
    for prefix, level in param_levels(params):
        for container_key in _ROUTING_HEADER_CONTAINER_KEYS:
            headers = level.get(container_key)
            if isinstance(headers, Mapping):
                for hdr_name in headers:
                    if is_disallowed_routing_header(str(hdr_name)):
                        bad.add(f"{prefix}{container_key}.{hdr_name}")
            elif isinstance(headers, (list, tuple)):
                for item in headers:
                    if isinstance(item, (list, tuple)) and len(item) >= 1:
                        hdr_name = str(item[0])
                        if is_disallowed_routing_header(hdr_name):
                            bad.add(f"{prefix}{container_key}.{hdr_name}")
    return sorted(bad)


def find_disallowed_custom_provider_keys(provider_entry: Any) -> list[str]:
    """Return sorted endpoint/connection/vertex/routing-header keys on a ``custom_providers`` entry.

    Inspects top-level keys (including ``model_kwargs`` and ``default_headers``)
    and any nested ``parameters`` mapping.
    """
    if not isinstance(provider_entry, Mapping):
        return []
    bad = find_disallowed_routing_param_keys(provider_entry)
    bad.extend(find_disallowed_routing_header_keys(provider_entry))
    nested_params = provider_entry.get("parameters")
    if isinstance(nested_params, Mapping):
        bad.extend(
            f"parameters.{k}" for k in find_disallowed_routing_param_keys(nested_params)
        )
        bad.extend(
            f"parameters.{k}" for k in find_disallowed_routing_header_keys(nested_params)
        )
    return sorted(set(bad))


def _raise_shared_key_endpoint_refused(message: str) -> NoReturn:
    raise HTTPException(
        status_code=400,
        detail={
            "message": message,
            "type": TEAM_SHARED_KEY_ENDPOINT_REFUSED_TYPE,
            "link": _TEAM_SETTINGS_LINK,
        },
    )


def enforce_shared_byok_endpoint_policy(
    *,
    user_id: str,
    model_name: str,
    byok_config: Mapping[str, Any],
    base_url: str | None,
    manifest_base_url: str | None,
    custom_config: Mapping[str, Any] | None = None,
    custom_provider_config: Mapping[str, Any] | None = None,
    holder_custom_provider_config: Mapping[str, Any] | None = None,
    require_holder_custom_provider: bool = False,
    holding_provider: str | None = None,
) -> None:
    """Reject custom endpoint/connection/header overrides when using a team-shared BYOK key.

    No-op when team sharing is disabled or ``user_id`` is the credential holder itself.
    When ``credential_user_id(user_id) != user_id``:
    1. Rejects any ``ENDPOINT_PARAM_KEYS``, ``CONNECTION_PARAM_KEYS``,
       ``VERTEX_PARAM_KEYS``, or routing-altering headers (including under
       ``model_kwargs``) in ``custom_config["parameters"]``.
    2. Rejects any such keys on ``custom_provider_config`` (the member's custom
       provider entry, if any), and rejects when the member's ``parent_provider``
       disagrees with the holder's custom provider (or shadowed built-in provider).
    3. When ``require_holder_custom_provider`` is True (non-manifest provider slug),
       requires ``holder_custom_provider_config`` to exist with a valid
       ``parent_provider``; otherwise refuses with 400 before any client is built.
    4. Ensures ``base_url`` comes strictly from the holder's saved non-empty
       ``byok_config["base_url"]`` or ``manifest_base_url`` (from the holder's
       parent provider or the manifest default).
    """
    if not uses_shared_team_credential(user_id):
        return

    if custom_config is not None:
        bad_keys = sorted(
            {
                *find_disallowed_routing_param_keys(custom_config.get("parameters")),
                *find_disallowed_routing_header_keys(custom_config.get("parameters")),
            }
        )
        if bad_keys:
            keys_str = ", ".join(f"parameters.{k}" for k in bad_keys)
            _raise_shared_key_endpoint_refused(
                f"Model '{model_name}' uses a team-shared API key and cannot set custom "
                f"endpoint, connection, or routing header parameters ({keys_str}). "
                "Remove them in Settings."
            )

    if custom_provider_config is not None:
        bad_cp_keys = find_disallowed_custom_provider_keys(custom_provider_config)
        if bad_cp_keys:
            keys_str = ", ".join(bad_cp_keys)
            _raise_shared_key_endpoint_refused(
                f"Model '{model_name}' uses a team-shared API key and its custom provider "
                f"cannot set endpoint, connection, or routing header parameters ({keys_str}). "
                "Remove them in Settings."
            )

    if require_holder_custom_provider:
        holder_parent = (
            holder_custom_provider_config.get("parent_provider")
            if isinstance(holder_custom_provider_config, Mapping)
            else None
        )
        if not isinstance(holder_parent, str) or not holder_parent.strip():
            _raise_shared_key_endpoint_refused(
                f"Model '{model_name}' uses a team-shared API key for a custom provider "
                "that is not defined by the credential holder."
            )

    if custom_provider_config is not None:
        member_parent = custom_provider_config.get("parent_provider")
        if holder_custom_provider_config is not None:
            expected_parent = holder_custom_provider_config.get("parent_provider")
            if member_parent != expected_parent:
                _raise_shared_key_endpoint_refused(
                    f"Model '{model_name}' uses a team-shared API key and its custom provider "
                    f"parent ('{member_parent}') does not match the credential holder's "
                    f"definition ('{expected_parent}')."
                )
        elif holding_provider and member_parent != holding_provider:
            _raise_shared_key_endpoint_refused(
                f"Model '{model_name}' uses a team-shared API key and cannot shadow "
                f"provider '{holding_provider}' with parent '{member_parent}'."
            )

    raw_holder_base_url = byok_config.get("base_url")
    holder_base_url = (
        raw_holder_base_url.strip()
        if isinstance(raw_holder_base_url, str) and raw_holder_base_url.strip()
        else None
    )
    expected_base_url = (
        holder_base_url if holder_base_url is not None else manifest_base_url
    )
    effective_base_url = (
        base_url.strip()
        if isinstance(base_url, str) and base_url.strip()
        else (None if base_url is None else base_url)
    )
    # Reject any personal custom model whose effective resolved endpoint lands on a
    # catalog-defined provider variant's bound_base_url (even when inherited from holder).
    if custom_config is not None:
        from src.dalton.services.team_model_catalog.transport import (
            check_custom_model_against_catalog_variants,
        )

        check_custom_model_against_catalog_variants(
            resolved_provider=holding_provider or str(custom_config.get("provider") or ""),
            resolved_base_url=effective_base_url,
            model_name=model_name,
        )
    if effective_base_url != expected_base_url:
        _raise_shared_key_endpoint_refused(
            f"Model '{model_name}' uses a team-shared API key and can only connect to "
            "the holder's configured base URL or the provider's default endpoint."
        )
