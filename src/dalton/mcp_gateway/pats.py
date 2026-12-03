"""Personal Access Tokens (PAT) for non-OAuth remote MCP gateway clients.

Core-universal module (zero deployment-proprietary or single-vendor identifiers).
Mounted only when ``CapabilityId.MCP_GATEWAY`` is enabled.

- Static Bearer tokens with format ``dmcp_<32 random bytes base64url>``.
- Database stores only the SHA-256 hex digest (``token_hash``) and the first 8
  display characters (``token_prefix``); plaintext is returned once at creation.
- Exclusively accepted on ``/mcp``; global REST routes reject ``dmcp_`` tokens.
"""

from __future__ import annotations

import hmac
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from pydantic import BaseModel, Field

from src.dalton.access_tiers import get_user_tier
from src.dalton.company_identity import is_company_system_user
from src.dalton.mcp_gateway.oauth import (
    _CONTROL_CHAR_RE,
    _NO_STORE_HEADERS,
    _RESOURCE_SCOPE_SET,
    MCP_RESOURCE_SCOPES,
    GrantCheckUnavailableError,
    _check_member_active,
    _ensure_gateway_enabled,
    _require_interactive_user_session,
    _sha256_hex,
)
from src.server.database.pool import get_db_connection
from src.server.database.shared_workspaces import is_holder
from src.server.services import account as accounts
from src.server.utils.api import CurrentUserId

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MCP_PAT_PREFIX = "dmcp_"
MCP_PAT_TOKEN_BYTES = 32
MCP_PAT_PREFIX_DISPLAY_LEN = 8
MCP_PAT_MAX_NAME_CHARS = 120
MCP_PAT_EXPIRY_DAYS_OPTIONS: frozenset[int] = frozenset({30, 90})
MCP_PAT_LAST_USED_THROTTLE_SECONDS = 60
MCP_PAT_SCOPES: tuple[str, ...] = MCP_RESOURCE_SCOPES
_ALLOWED_USER_TIERS: frozenset[str] = frozenset({"admin", "internal", "external"})


# ---------------------------------------------------------------------------
# Principal & Token Helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class McpPatPrincipal:
    """Verified PAT identity for ``/mcp`` requests."""

    user_id: str
    pat_id: str
    scopes: tuple[str, ...]
    tier: str
    name: str


def is_mcp_pat(token: str) -> bool:
    """Return True if ``token`` carries the Dalton MCP PAT prefix (``dmcp_``)."""
    return isinstance(token, str) and token.startswith(MCP_PAT_PREFIX)


def generate_mcp_pat_token() -> tuple[str, str, str]:
    """Generate ``(raw_token, sha256_hex_hash, display_prefix_8)``.

    Format: ``dmcp_<32 random bytes base64url>``.
    """
    raw = f"{MCP_PAT_PREFIX}{secrets.token_urlsafe(MCP_PAT_TOKEN_BYTES)}"
    return raw, _sha256_hex(raw), raw[:MCP_PAT_PREFIX_DISPLAY_LEN]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _normalize_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    return None


def _serialize_pat_row(row: dict[str, Any]) -> dict[str, Any]:
    created_at = _normalize_dt(row.get("created_at"))
    last_used_at = _normalize_dt(row.get("last_used_at"))
    expires_at = _normalize_dt(row.get("expires_at"))
    return {
        "id": str(row["id"]),
        "name": str(row["name"]),
        "token_prefix": str(row["token_prefix"]),
        "scopes": [str(s) for s in (row.get("scopes") or [])],
        "created_at": created_at.isoformat() if created_at else None,
        "last_used_at": last_used_at.isoformat() if last_used_at else None,
        "expires_at": expires_at.isoformat() if expires_at else None,
    }


# ---------------------------------------------------------------------------
# Database Helpers
# ---------------------------------------------------------------------------


async def _db_insert_pat(
    *,
    pat_id: str,
    user_id: str,
    name: str,
    token_hash: str,
    token_prefix: str,
    scopes: list[str],
    expires_at: datetime | None,
) -> dict[str, Any]:
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                INSERT INTO dalton_mcp_pats (
                    id, user_id, name, token_hash, token_prefix, scopes, expires_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id, user_id, name, token_prefix, scopes,
                          created_at, last_used_at, expires_at, revoked_at
                """,
                (pat_id, user_id, name, token_hash, token_prefix, scopes, expires_at),
            )
            row = await cur.fetchone()
    if row is None:
        raise RuntimeError("Failed to insert MCP personal access token")
    return dict(row)


async def _db_list_pats_for_user(user_id: str) -> list[dict[str, Any]]:
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT id, user_id, name, token_prefix, scopes,
                       created_at, last_used_at, expires_at, revoked_at
                FROM dalton_mcp_pats
                WHERE user_id = %s AND revoked_at IS NULL
                ORDER BY created_at DESC
                """,
                (user_id,),
            )
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def _db_get_pat_by_hash(token_hash: str) -> dict[str, Any] | None:
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT id, user_id, name, token_hash, token_prefix, scopes,
                       created_at, last_used_at, expires_at, revoked_at
                FROM dalton_mcp_pats
                WHERE token_hash = %s
                """,
                (token_hash,),
            )
            row = await cur.fetchone()
    return dict(row) if row else None


async def _db_revoke_pat(pat_id: str, *, expected_user_id: str) -> bool:
    try:
        UUID(str(pat_id))
    except ValueError:
        return False
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                UPDATE dalton_mcp_pats
                SET revoked_at = NOW()
                WHERE id = %s AND user_id = %s AND revoked_at IS NULL
                RETURNING id
                """,
                (pat_id, expected_user_id),
            )
            row = await cur.fetchone()
    return row is not None


async def _db_touch_pat_last_used(
    pat_id: str,
    *,
    now: datetime,
    min_interval_seconds: int = MCP_PAT_LAST_USED_THROTTLE_SECONDS,
) -> bool:
    threshold = now - timedelta(seconds=min_interval_seconds)
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                UPDATE dalton_mcp_pats
                SET last_used_at = %s
                WHERE id = %s
                  AND revoked_at IS NULL
                  AND (last_used_at IS NULL OR last_used_at <= %s)
                RETURNING id
                """,
                (now, pat_id, threshold),
            )
            row = await cur.fetchone()
    return row is not None


# ---------------------------------------------------------------------------
# Verification for `/mcp`
# ---------------------------------------------------------------------------


def _pat_unauthorized(detail: str = "Invalid, expired, or revoked personal access token") -> HTTPException:
    return HTTPException(
        status_code=401,
        detail=detail,
        headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
    )


def _pat_unavailable(detail: str = "Personal access token verification temporarily unavailable") -> HTTPException:
    return HTTPException(
        status_code=503,
        detail=detail,
        headers={"Retry-After": "5", "Cache-Control": "no-store"},
    )


async def verify_mcp_pat(token: str) -> McpPatPrincipal:
    """Verify a ``dmcp_...`` Bearer PAT exclusively for ``/mcp``.

    Checks:
    1. Prefix and SHA-256 hash lookup (constant-time comparison).
    2. Unrevoked and unexpired.
    3. Account is not a company system identity or shared-workspace holder.
    4. Live team member active status (reusing Step 1 ``_check_member_active``).
    5. User tier via ``get_user_tier`` (external, internal, and admin are allowed).
    6. Throttled ``last_used_at`` update (at most once per 60 seconds).
    """
    if not is_mcp_pat(token) or len(token) <= len(MCP_PAT_PREFIX):
        raise _pat_unauthorized()

    token_hash = _sha256_hex(token)
    try:
        row = await _db_get_pat_by_hash(token_hash)
    except Exception as exc:
        logger.warning("MCP PAT DB lookup failed: %s", type(exc).__name__)
        raise _pat_unavailable() from exc

    if row is None:
        raise _pat_unauthorized()

    stored_hash = str(row.get("token_hash") or "")
    if not stored_hash or not hmac.compare_digest(stored_hash, token_hash):
        raise _pat_unauthorized()

    if row.get("revoked_at") is not None:
        raise _pat_unauthorized()

    now = _utc_now()
    expires_at = _normalize_dt(row.get("expires_at"))
    if expires_at is not None and expires_at <= now:
        raise _pat_unauthorized()

    user_id = str(row.get("user_id") or "").strip()
    if not user_id:
        raise _pat_unauthorized()

    if is_company_system_user(user_id) or is_holder(user_id):
        raise HTTPException(status_code=403, detail="Caller identity is not permitted")

    try:
        member_ok, _ = await _check_member_active(user_id)
    except GrantCheckUnavailableError as exc:
        raise _pat_unavailable("Member status verification temporarily unavailable") from exc
    if not member_ok:
        raise _pat_unauthorized("Account is no longer active")

    (await accounts.read_standing(user_id, unknown_on_cache_error=True)).refuse_if_suspended()

    tier = await get_user_tier(user_id)
    if tier not in _ALLOWED_USER_TIERS:
        raise HTTPException(status_code=403, detail="Caller identity is not permitted")

    raw_scopes = [str(s) for s in (row.get("scopes") or [])]
    effective_scopes = tuple(
        dict.fromkeys(s for s in raw_scopes if s in _RESOURCE_SCOPE_SET)
    )
    if not effective_scopes:
        raise _pat_unauthorized()

    pat_id = str(row["id"])
    last_used_at = _normalize_dt(row.get("last_used_at"))
    should_touch = (
        last_used_at is None
        or (now - last_used_at).total_seconds() >= MCP_PAT_LAST_USED_THROTTLE_SECONDS
    )
    if should_touch:
        try:
            await _db_touch_pat_last_used(
                pat_id,
                now=now,
                min_interval_seconds=MCP_PAT_LAST_USED_THROTTLE_SECONDS,
            )
        except Exception as exc:
            logger.warning(
                "Failed to update last_used_at for MCP PAT id=%s: %s",
                pat_id,
                type(exc).__name__,
            )

    return McpPatPrincipal(
        user_id=user_id,
        pat_id=pat_id,
        scopes=effective_scopes,
        tier=tier,
        name=str(row.get("name") or ""),
    )


# ---------------------------------------------------------------------------
# Management Router (`/api/v1/oauth/mcp/pats`)
# ---------------------------------------------------------------------------


class CreateMcpPatRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=MCP_PAT_MAX_NAME_CHARS)
    scopes: list[str] = Field(..., min_length=1)
    expires_in_days: Literal[30, 90] | None = Field(default=None)


def build_pat_router() -> APIRouter:
    """Build the personal access token management router under ``/api/v1/oauth/mcp/pats``."""
    router = APIRouter()

    @router.get("/api/v1/oauth/mcp/pats")
    async def list_mcp_pats(
        request: Request,
        user_id: CurrentUserId,
    ) -> JSONResponse:
        _ensure_gateway_enabled()
        _require_interactive_user_session(request, user_id)
        rows = await _db_list_pats_for_user(user_id)
        return JSONResponse(
            content={"pats": [_serialize_pat_row(r) for r in rows]},
            headers=_NO_STORE_HEADERS,
        )

    @router.post("/api/v1/oauth/mcp/pats", status_code=201)
    async def create_mcp_pat(
        body: CreateMcpPatRequest,
        request: Request,
        user_id: CurrentUserId,
    ) -> JSONResponse:
        _ensure_gateway_enabled()
        _require_interactive_user_session(request, user_id)

        try:
            member_ok, _ = await _check_member_active(user_id)
        except GrantCheckUnavailableError as exc:
            raise _pat_unavailable("Member status unavailable") from exc
        if not member_ok:
            raise HTTPException(status_code=403, detail="Account must be an active member")

        clean_name = body.name.strip()
        if not clean_name or len(clean_name) > MCP_PAT_MAX_NAME_CHARS or _CONTROL_CHAR_RE.search(clean_name):
            raise HTTPException(status_code=400, detail="Please enter a valid token name")

        deduped_scopes = list(dict.fromkeys(s.strip() for s in body.scopes if isinstance(s, str) and s.strip()))
        invalid_scopes = [s for s in deduped_scopes if s not in _RESOURCE_SCOPE_SET]
        if not deduped_scopes or invalid_scopes:
            raise HTTPException(
                status_code=400,
                detail=f"Scopes must be chosen from: {', '.join(MCP_PAT_SCOPES)}",
            )

        if body.expires_in_days is not None and body.expires_in_days not in MCP_PAT_EXPIRY_DAYS_OPTIONS:
            raise HTTPException(
                status_code=400,
                detail="Expiration must be 30 days, 90 days, or no expiration",
            )

        now = _utc_now()
        expires_at = (
            now + timedelta(days=body.expires_in_days)
            if body.expires_in_days is not None
            else None
        )
        pat_id = str(uuid4())
        raw_token, token_hash, token_prefix = generate_mcp_pat_token()

        row = await _db_insert_pat(
            pat_id=pat_id,
            user_id=user_id,
            name=clean_name,
            token_hash=token_hash,
            token_prefix=token_prefix,
            scopes=deduped_scopes,
            expires_at=expires_at,
        )
        payload = _serialize_pat_row(row)
        payload["token"] = raw_token
        return JSONResponse(status_code=201, content=payload, headers=_NO_STORE_HEADERS)

    @router.delete("/api/v1/oauth/mcp/pats/{pat_id}")
    async def delete_mcp_pat(
        pat_id: str,
        request: Request,
        user_id: CurrentUserId,
    ) -> JSONResponse:
        _ensure_gateway_enabled()
        _require_interactive_user_session(request, user_id)
        revoked = await _db_revoke_pat(pat_id, expected_user_id=user_id)
        if not revoked:
            raise HTTPException(status_code=404, detail="Personal access token not found")
        return JSONResponse(
            content={"revoked": True, "id": pat_id},
            headers=_NO_STORE_HEADERS,
        )

    return router


__all__ = [
    "CreateMcpPatRequest",
    "MCP_PAT_EXPIRY_DAYS_OPTIONS",
    "MCP_PAT_LAST_USED_THROTTLE_SECONDS",
    "MCP_PAT_MAX_NAME_CHARS",
    "MCP_PAT_PREFIX",
    "MCP_PAT_PREFIX_DISPLAY_LEN",
    "MCP_PAT_SCOPES",
    "MCP_PAT_TOKEN_BYTES",
    "McpPatPrincipal",
    "build_pat_router",
    "generate_mcp_pat_token",
    "is_mcp_pat",
    "verify_mcp_pat",
]
