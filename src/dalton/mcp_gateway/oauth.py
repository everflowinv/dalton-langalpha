"""OAuth 2.1 authorization layer, `/mcp` token verifier, and grant management.

Core-universal module (zero deployment-proprietary or single-vendor identifiers).
Mounted only when ``CapabilityId.MCP_GATEWAY`` is enabled.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID, uuid4

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from jwt import PyJWK
from mcp.shared.auth import (
    OAuthClientMetadata,
    OAuthMetadata,
    ProtectedResourceMetadata,
)
from psycopg.rows import dict_row
from psycopg.types.json import Json
from pydantic import BaseModel, Field
from starlette.formparsers import MultiPartParser

from src.dalton.access_tiers import check_team_member_status_live, get_user_tier
from src.dalton.auth.sessions import extract_client_ip
from src.dalton.capabilities import CapabilityId, has_capability
from src.dalton.company_identity import is_company_system_user
from src.dalton.settings import (
    get_dalton_public_app_url,
    get_mcp_allowed_redirect_uris_raw,
    get_mcp_oauth_prev_public_key_pem,
    get_mcp_oauth_private_key_pem,
    get_mcp_public_url_override,
    is_dalton_single_user_oss_mode,
)
from src.server.auth import oauth_resource
from src.server.auth.oauth_resource import OAuthPrincipal
from src.server.database.pool import get_db_connection
from src.server.database.shared_workspaces import is_holder
from src.server.utils.api import CurrentUserId, caller_of
from src.utils.egress_guard import (
    EgressBlockedError,
    is_public_address,
    pin_public_url,
)
from src.utils.cache.redis_cache import get_cache_client

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants & Scope Catalog
# ---------------------------------------------------------------------------

MCP_RESOURCE_SCOPES: tuple[str, ...] = (
    "agent:read",
    "data:read",
    "agent:run",
    "workspace:write",
)
MCP_SUPPORTED_SCOPES: tuple[str, ...] = (
    *MCP_RESOURCE_SCOPES,
    "offline_access",
)
_SUPPORTED_SCOPE_SET: frozenset[str] = frozenset(MCP_SUPPORTED_SCOPES)
_RESOURCE_SCOPE_SET: frozenset[str] = frozenset(MCP_RESOURCE_SCOPES)

SCOPE_DESCRIPTIONS: dict[str, dict[str, str]] = {
    "agent:read": {
        "label": "读取智能体与工作区状态",
        "description": "查看您的工作区列表、文件、研究任务进度与结果、已发布报告、自选股与持仓。",
    },
    "data:read": {
        "label": "检索研究库与市场数据",
        "description": "检索授权研究库文档、实时行情、财务报表、公告与宏观数据。",
    },
    "agent:run": {
        "label": "提交后台研究与建模任务",
        "description": "在您的工作区中派发异步研究分析、公司建模或运行个人自动化任务。",
    },
    "workspace:write": {
        "label": "创建工作区与写入文件",
        "description": "新建个人工作区及在您的工作区内创建或更新文档文件。",
    },
    "offline_access": {
        "label": "保持长期授权连接",
        "description": "连续使用会自动续期，可随时在设置里断开。",
    },
}

AUTH_REQUEST_TTL_SECONDS = 600
AUTH_CODE_TTL_SECONDS = 60
AUTH_CODE_USED_MARKER_TTL_SECONDS = 300
ACCESS_TOKEN_TTL_SECONDS = 3600
REFRESH_TOKEN_TTL_DAYS = 30
GRANT_LIVENESS_CACHE_TTL_SECONDS = 30
GRANT_REVOKED_TOMBSTONE_TTL_SECONDS = GRANT_LIVENESS_CACHE_TTL_SECONDS + 30
GRANT_VERSION_WATERMARK_TTL_SECONDS = GRANT_REVOKED_TOMBSTONE_TTL_SECONDS + 60
CIMD_CACHE_TTL_SECONDS = 3600
CIMD_FETCH_TIMEOUT_SECONDS = 5.0
CIMD_MAX_RESPONSE_BYTES = 65_536
CIMD_RATE_LIMIT_PER_MINUTE = 30
CIMD_RATE_LIMIT_WINDOW_SECONDS = 60
CIMD_MAX_CONCURRENCY = 8

DCR_MAX_BODY_BYTES = 16_384
TOKEN_MAX_BODY_BYTES = 16_384
DCR_MAX_REDIRECT_URIS = 10
DCR_MAX_CLIENT_NAME_CHARS = 120
DCR_MAX_URI_CHARS = 2048
DCR_MAX_SCOPE_CHARS = 512
DCR_RATE_LIMIT_PER_HOUR = 10
DCR_GLOBAL_RATE_LIMIT_PER_HOUR = 100
DCR_RATE_LIMIT_WINDOW_SECONDS = 3600

_LEEWAY_SECONDS = 30
# Extra 300s covers access tokens minted by an in-flight refresh rotation waiting on
# the grant lock after the revocation key is written and before the lock is released.
AUTHZ_REVOKED_TTL_SECONDS = ACCESS_TOKEN_TTL_SECONDS + _LEEWAY_SECONDS + 300
_NO_STORE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
}
_CONSENT_SECURITY_HEADERS: dict[str, str] = {
    **_NO_STORE_HEADERS,
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
}
_PKCE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43,128}$")
_PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

_SIXTOFOUR_NET = ipaddress.IPv6Network("2002::/16")
_NAT64_WELL_KNOWN_NET = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_NET = ipaddress.IPv6Network("64:ff9b:1::/48")

_GETDEL_LUA = """
local val = redis.call('GET', KEYS[1])
if val then
    redis.call('DEL', KEYS[1])
end
return val
"""

_CONSUME_CODE_AND_MARK_LUA = """
local val = redis.call('GET', KEYS[1])
if val then
    redis.call('DEL', KEYS[1])
    redis.call('SETEX', KEYS[2], tonumber(ARGV[1]), ARGV[2])
    return {'consumed', val}
end
local used = redis.call('GET', KEYS[2])
if used then
    return {'already_used', used}
end
return {'missing', ''}
"""

_INVALIDATE_GRANT_CACHE_LUA = """
local new_ver = tonumber(ARGV[1]) or 0
local ver_ttl = tonumber(ARGV[2]) or 120
local write_tomb = ARGV[3] == '1'
local tomb_ttl = tonumber(ARGV[4]) or 60
local cur_ver = tonumber(redis.call('GET', KEYS[2]) or '0') or 0
if new_ver > cur_ver then
    redis.call('SETEX', KEYS[2], ver_ttl, tostring(new_ver))
elseif cur_ver > 0 then
    redis.call('EXPIRE', KEYS[2], ver_ttl)
end
if write_tomb then
    redis.call('SETEX', KEYS[3], tomb_ttl, '1')
end
redis.call('DEL', KEYS[1])
return 1
"""

_BACKFILL_GRANT_CACHE_LUA = """
local obs_ver = tonumber(ARGV[1]) or 0
local cache_ttl = tonumber(ARGV[2]) or 30
local payload = ARGV[3]
if redis.call('EXISTS', KEYS[3]) == 1 then
    return 'revoked'
end
local min_ver = tonumber(redis.call('GET', KEYS[2]) or '0') or 0
if obs_ver < min_ver then
    return 'stale'
end
redis.call('SETEX', KEYS[1], cache_ttl, payload)
return 'ok'
"""

# Memoize parsed keys by raw env text so tests mutating env vars always see fresh keys.
_cached_priv_key_pair: tuple[str, rsa.RSAPrivateKey, str, dict[str, Any]] | None = None
_cached_prev_pub_pair: tuple[str, str, dict[str, Any]] | None = None

# Bounded global concurrency for outbound CIMD metadata fetches.
_cimd_inflight_count = 0


class GrantCheckUnavailableError(RuntimeError):
    """Raised when grant or membership liveness cannot be verified due to transient outage."""


class GrantCachePurgeError(RuntimeError):
    """Raised when revocation tombstone / positive-cache purge fails in Redis."""


class AuthCodeStoreUnavailableError(RuntimeError):
    """Raised when atomic authorization-code consumption fails in Redis."""


class GrantVersionMismatchError(RuntimeError):
    """Raised when a grant was concurrently updated or revoked before token issuance."""


class CimdRateLimitError(RuntimeError):
    """Raised when CIMD outbound fetch exceeds per-IP rate limit or global concurrency cap."""

    def __init__(self, message: str, *, status_code: int = 429) -> None:
        super().__init__(message)
        self.status_code = status_code


# ---------------------------------------------------------------------------
# Configuration (Strict HTTPS Public Origin) & RSA Key Helpers
# ---------------------------------------------------------------------------


def _normalize_https_origin(raw: str) -> str:
    """Validate and canonicalize an ``https://`` public origin (no path/query/fragment/userinfo).

    Raises ``ValueError`` for non-HTTPS (including ``http://``) or malformed values.
    """
    cleaned = (raw or "").strip()
    if not cleaned:
        raise ValueError("MCP gateway public URL is not configured")
    if _CONTROL_CHAR_RE.search(cleaned):
        raise ValueError("MCP gateway public URL contains control characters")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError("MCP gateway requires an https:// public URL")
    if parsed.username or parsed.password:
        raise ValueError("MCP gateway public URL must not contain userinfo")
    if parsed.query or parsed.fragment:
        raise ValueError("MCP gateway public URL must not contain query or fragment")
    if parsed.path not in ("", "/"):
        raise ValueError("MCP gateway public URL must be an origin without path")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("MCP gateway public URL missing hostname")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("MCP gateway public URL has invalid port") from exc
    host_netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != 443:
        return f"https://{host_netloc}:{port}"
    return f"https://{host_netloc}"


def validate_mcp_public_base_url() -> str:
    """Return canonical ``https://<host>`` origin or raise ``ValueError`` if misconfigured/HTTP."""
    explicit = get_mcp_public_url_override()
    raw = explicit if explicit else get_dalton_public_app_url().strip()
    return _normalize_https_origin(raw)


def get_mcp_public_base_url() -> str:
    """Return canonical ``https://<host>`` origin, or empty string if unset or non-HTTPS."""
    try:
        return validate_mcp_public_base_url()
    except ValueError:
        return ""


def get_mcp_resource_url() -> str:
    """Return canonical MCP resource identifier (`https://<host>/mcp`), or empty string."""
    base = get_mcp_public_base_url()
    return f"{base}/mcp" if base else ""


def get_mcp_allowed_redirect_uris() -> frozenset[str] | None:
    """Return optional stricter redirect URI allowlist from ``DALTON_MCP_ALLOWED_REDIRECT_URIS``.

    Default is ``None`` (no extra global allowlist restriction; clients use their
    own verified CIMD/DCR redirect URIs under the generic HTTPS / RFC 8252 rules).
    """
    extra = get_mcp_allowed_redirect_uris_raw()
    if not extra:
        return None
    allowed = {item.strip() for item in extra.split(",") if item.strip()}
    return frozenset(allowed) if allowed else None


def _decode_pem_env(raw: str) -> bytes:
    """Accept multi-line PEM, `\\n`-escaped single-line PEM, or base64-encoded PEM."""
    text = raw.strip()
    if not text:
        raise RuntimeError("Empty PEM value")
    if "\\n" in text and "-----BEGIN " in text:
        text = text.replace("\\n", "\n")
    if "-----BEGIN " in text:
        return text.encode("utf-8")
    try:
        decoded = base64.b64decode(text, validate=True)
    except Exception as exc:
        raise RuntimeError("Invalid base64 PEM value") from exc
    if b"-----BEGIN " not in decoded:
        raise RuntimeError("Decoded value is not a PEM block")
    return decoded


def _rsa_public_kid_and_jwk(public_key: rsa.RSAPublicKey) -> tuple[str, dict[str, Any]]:
    der = public_key.public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    kid = hashlib.sha256(der).hexdigest()[:16]
    jwk_dict = jwt.algorithms.RSAAlgorithm.to_jwk(public_key, as_dict=True)
    jwk_dict["kid"] = kid
    jwk_dict["use"] = "sig"
    jwk_dict["alg"] = "RS256"
    return kid, jwk_dict


def load_signing_key() -> tuple[rsa.RSAPrivateKey, str, dict[str, Any]]:
    """Load the RS256 private signing key from ``DALTON_MCP_OAUTH_PRIVATE_KEY_PEM``."""
    global _cached_priv_key_pair
    raw = get_mcp_oauth_private_key_pem()
    if not raw:
        raise RuntimeError("DALTON_MCP_OAUTH_PRIVATE_KEY_PEM is not configured")
    if _cached_priv_key_pair is not None and _cached_priv_key_pair[0] == raw:
        return (
            _cached_priv_key_pair[1],
            _cached_priv_key_pair[2],
            dict(_cached_priv_key_pair[3]),
        )
    pem_bytes = _decode_pem_env(raw)
    loaded = serialization.load_pem_private_key(pem_bytes, password=None)
    if not isinstance(loaded, rsa.RSAPrivateKey):
        raise RuntimeError("DALTON_MCP_OAUTH_PRIVATE_KEY_PEM must be an RSA private key")
    kid, jwk_dict = _rsa_public_kid_and_jwk(loaded.public_key())
    _cached_priv_key_pair = (raw, loaded, kid, jwk_dict)
    return loaded, kid, dict(jwk_dict)


def _load_prev_public_jwk() -> tuple[str, dict[str, Any]] | None:
    """Optionally load previous public key PEM for rotation overlap."""
    global _cached_prev_pub_pair
    raw = get_mcp_oauth_prev_public_key_pem()
    if not raw:
        return None
    if _cached_prev_pub_pair is not None and _cached_prev_pub_pair[0] == raw:
        return _cached_prev_pub_pair[1], dict(_cached_prev_pub_pair[2])
    pem_bytes = _decode_pem_env(raw)
    loaded = serialization.load_pem_public_key(pem_bytes)
    if not isinstance(loaded, rsa.RSAPublicKey):
        raise RuntimeError(
            "DALTON_MCP_OAUTH_PREV_PUBLIC_KEY_PEM must be an RSA public key"
        )
    kid, jwk_dict = _rsa_public_kid_and_jwk(loaded)
    _cached_prev_pub_pair = (raw, kid, jwk_dict)
    return kid, dict(jwk_dict)


def has_local_signing_key() -> bool:
    return bool(get_mcp_oauth_private_key_pem())


def get_public_jwks() -> dict[str, list[dict[str, Any]]]:
    """Build the public JWKS document (current key + optional previous rotation key)."""
    keys: list[dict[str, Any]] = []
    seen_kids: set[str] = set()
    if has_local_signing_key():
        _, kid, jwk_dict = load_signing_key()
        keys.append(jwk_dict)
        seen_kids.add(kid)
    prev = _load_prev_public_jwk()
    if prev is not None and prev[0] not in seen_kids:
        keys.append(prev[1])
        seen_kids.add(prev[0])
    return {"keys": keys}


def get_local_verification_keys() -> dict[str, PyJWK]:
    """Return ``{kid: PyJWK}`` derived locally from configured PEM env vars."""
    jwks = get_public_jwks()["keys"]
    out: dict[str, PyJWK] = {}
    for item in jwks:
        kid = item.get("kid")
        if isinstance(kid, str) and kid:
            out[kid] = PyJWK.from_dict(item, algorithm="RS256")
    return out


# ---------------------------------------------------------------------------
# Generic Redirect URI Validation & RFC 8252 Loopback Matching
# ---------------------------------------------------------------------------


def validate_redirect_uri_syntax(uri: str) -> dict[str, Any]:
    """Validate a redirect URI under generic HTTPS + RFC 8252 numeric loopback rules.

    - Rejects userinfo, fragments, wildcards (``*``), control chars, and ``*.localhost``.
    - Allows ``https://<host>[:port]/...`` (any non-localhost host).
    - Allows ``http://127.0.0.1``, ``http://[::1]`` and ``http://localhost`` (any port).
      RFC 8252 prefers the numeric forms, but Claude Code's client metadata
      registers and sends ``http://localhost/callback``, so the name is accepted
      as loopback too (http only).
    """
    if not isinstance(uri, str) or not uri or len(uri) > DCR_MAX_URI_CHARS:
        raise ValueError("Invalid redirect_uri length")
    if _CONTROL_CHAR_RE.search(uri) or any(ch.isspace() for ch in uri):
        raise ValueError("redirect_uri contains invalid characters")
    if "*" in uri:
        raise ValueError("redirect_uri must not contain wildcards")
    if "#" in uri:
        raise ValueError("redirect_uri must not contain a fragment")

    parsed = urlsplit(uri)
    scheme = parsed.scheme.lower()
    if parsed.username or parsed.password:
        raise ValueError("redirect_uri must not contain userinfo")
    if parsed.fragment:
        raise ValueError("redirect_uri must not contain a fragment")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise ValueError("redirect_uri missing hostname")
    if hostname.endswith(".localhost") or (hostname == "localhost" and scheme != "http"):
        raise ValueError("localhost redirect_uri is only accepted as http loopback")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid redirect_uri port") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("redirect_uri port out of range")

    is_loopback = False
    if scheme == "http":
        if hostname not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError(
                "http redirect_uri is only allowed for loopback 127.0.0.1, [::1] or localhost"
            )
        is_loopback = True
    elif scheme != "https":
        raise ValueError("redirect_uri scheme must be https or RFC 8252 loopback http")

    host_display = f"[{hostname}]" if ":" in hostname else hostname
    origin_display = f"{scheme}://{host_display}" + (f":{port}" if port is not None else "")
    return {
        "scheme": scheme,
        "hostname": hostname,
        "port": port,
        "path": parsed.path,
        "query": parsed.query,
        "is_loopback": is_loopback,
        "origin_display": origin_display,
    }


def redirect_uri_matches_registered(
    requested_uri: str,
    registered_uris: list[str] | frozenset[str],
    *,
    allow_loopback_dynamic_port: bool,
) -> bool:
    """Match ``requested_uri`` against ``registered_uris``.

    - HTTPS URIs require exact string equality.
    - For native public clients (``allow_loopback_dynamic_port=True``), RFC 8252
      loopback URIs (``http://127.0.0.1:<port>`` or ``http://[::1]:<port>``)
      relax ONLY the port while requiring exact scheme, IP, path, and query match.
    """
    try:
        req_info = validate_redirect_uri_syntax(requested_uri)
    except ValueError:
        return False

    if not req_info["is_loopback"]:
        return requested_uri in registered_uris

    if not allow_loopback_dynamic_port:
        return requested_uri in registered_uris

    for reg in registered_uris:
        try:
            reg_info = validate_redirect_uri_syntax(reg)
        except ValueError:
            continue
        if (
            reg_info["is_loopback"]
            and reg_info["scheme"] == req_info["scheme"]
            and reg_info["hostname"] == req_info["hostname"]
            and reg_info["path"] == req_info["path"]
            and reg_info["query"] == req_info["query"]
        ):
            return True
    return False


# ---------------------------------------------------------------------------
# Hashing, PKCE, Redirect & Redis Helpers
# ---------------------------------------------------------------------------


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def compute_pkce_s256_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _verify_pkce_s256(code_verifier: str, expected_challenge: str) -> bool:
    if not code_verifier or not _PKCE_VERIFIER_RE.match(code_verifier):
        return False
    computed = compute_pkce_s256_challenge(code_verifier)
    return hmac.compare_digest(computed, expected_challenge)


def _build_redirect_url(redirect_uri: str, **params: str | None) -> str:
    parsed = urlsplit(redirect_uri)
    query_items = []
    if parsed.query:
        for pair in parsed.query.split("&"):
            if pair:
                query_items.append(pair)
    filtered = {k: v for k, v in params.items() if v is not None and v != ""}
    if filtered:
        query_items.append(urlencode(filtered))
    return urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, "&".join(query_items), "")
    )


def _oauth_error_response(
    error: str,
    description: str,
    *,
    status_code: int = 400,
    extra_headers: dict[str, str] | None = None,
) -> JSONResponse:
    headers = dict(_NO_STORE_HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    return JSONResponse(
        status_code=status_code,
        content={"error": error, "error_description": description},
        headers=headers,
    )


def _require_redis_client():
    cache = get_cache_client()
    if (
        cache is None
        or not getattr(cache, "enabled", False)
        or getattr(cache, "client", None) is None
    ):
        raise HTTPException(
            status_code=503,
            detail="OAuth state store unavailable",
        )
    return cache.client


async def _redis_set_json(key: str, payload: dict[str, Any], ttl: int) -> None:
    client = _require_redis_client()
    await client.setex(key, ttl, json.dumps(payload, separators=(",", ":")))


async def _redis_get_json(key: str) -> dict[str, Any] | None:
    client = _require_redis_client()
    raw = await client.get(key)
    if raw is None:
        return None
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    data = json.loads(raw)
    return data if isinstance(data, dict) else None


async def _redis_getdel_json(key: str) -> dict[str, Any] | None:
    client = _require_redis_client()
    getdel = getattr(client, "getdel", None)
    if callable(getdel):
        raw = await getdel(key)
    else:
        raw = await client.eval(_GETDEL_LUA, 1, key)
    if raw is None:
        return None
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    data = json.loads(raw)
    return data if isinstance(data, dict) else None


async def _redis_consume_code_and_mark_used(
    code_key: str,
    used_key: str,
    *,
    marker_payload: dict[str, Any],
    marker_ttl: int = AUTH_CODE_USED_MARKER_TTL_SECONDS,
) -> tuple[Literal["consumed", "already_used", "missing"], dict[str, Any] | None]:
    """Atomically consume an authorization code and write its bound replay marker.

    Distinguishes three outcomes:
    - ``("consumed", code_record)``: code existed and was atomically deleted + marked used.
    - ``("already_used", marker_record)``: code already consumed; returns stored replay marker.
    - ``("missing", None)``: code expired or never existed (neither key present).

    Never falls back to non-atomic two-step operations; raises
    ``AuthCodeStoreUnavailableError`` on Redis/Lua failures so callers return retryable 503.
    """
    try:
        client = _require_redis_client()
    except HTTPException as exc:
        raise AuthCodeStoreUnavailableError("OAuth state store unavailable") from exc

    eval_fn = getattr(client, "eval", None)
    if not callable(eval_fn):
        raise AuthCodeStoreUnavailableError("Atomic Redis Lua evaluation unavailable")

    marker_json = json.dumps(marker_payload, separators=(",", ":"))
    try:
        result = await eval_fn(
            _CONSUME_CODE_AND_MARK_LUA,
            2,
            code_key,
            used_key,
            str(marker_ttl),
            marker_json,
        )
    except Exception as exc:
        logger.error("Atomic auth-code Lua consumption failed: %s", type(exc).__name__)
        raise AuthCodeStoreUnavailableError("Atomic authorization code store failed") from exc

    if not isinstance(result, (list, tuple)) or len(result) < 2:
        raise AuthCodeStoreUnavailableError("Unexpected Lua response from authorization code store")

    raw_status, raw_payload = result[0], result[1]
    if isinstance(raw_status, (bytes, bytearray)):
        raw_status = raw_status.decode("utf-8")
    status = str(raw_status)

    if status == "missing":
        return "missing", None

    if isinstance(raw_payload, (bytes, bytearray)):
        raw_payload = raw_payload.decode("utf-8")
    try:
        parsed = json.loads(raw_payload) if raw_payload else None
    except Exception as exc:
        raise AuthCodeStoreUnavailableError("Corrupt authorization code payload") from exc

    if status == "consumed" and isinstance(parsed, dict):
        return "consumed", parsed
    if status == "already_used" and isinstance(parsed, dict):
        return "already_used", parsed
    raise AuthCodeStoreUnavailableError(f"Unexpected authorization code state: {status!r}")


def _replay_marker_matches_request(
    marker: dict[str, Any],
    *,
    client_id: str,
    redirect_uri: str,
    code_verifier: str,
) -> bool:
    """Verify replay marker binding (client_id, redirect_uri, PKCE S256) before revoking grant."""
    stored_cid = marker.get("client_id")
    stored_redir = marker.get("redirect_uri")
    stored_challenge = marker.get("code_challenge")
    stored_method = marker.get("code_challenge_method")
    if (
        not isinstance(stored_cid, str)
        or not isinstance(stored_redir, str)
        or not isinstance(stored_challenge, str)
        or stored_method != "S256"
    ):
        return False
    if not hmac.compare_digest(stored_cid, client_id):
        return False
    if stored_redir != redirect_uri:
        return False
    return _verify_pkce_s256(code_verifier, stored_challenge)


async def _invalidate_grant_cache_atomic(
    grant_id: str,
    *,
    min_version: int = 0,
    write_tombstone: bool,
) -> None:
    """Atomically advance grant version watermark, optionally set revocation tombstone, and delete positive cache."""
    try:
        cache = get_cache_client()
        if (
            cache is None
            or not getattr(cache, "enabled", False)
            or getattr(cache, "client", None) is None
        ):
            raise RuntimeError("Redis cache client unavailable")
        eval_fn = getattr(cache.client, "eval", None)
        if not callable(eval_fn):
            raise RuntimeError("Redis Lua eval unavailable")
        await eval_fn(
            _INVALIDATE_GRANT_CACHE_LUA,
            3,
            _grant_cache_key(grant_id),
            _grant_version_cache_key(grant_id),
            _grant_revoked_cache_key(grant_id),
            str(max(0, int(min_version))),
            str(GRANT_VERSION_WATERMARK_TTL_SECONDS),
            "1" if write_tombstone else "0",
            str(GRANT_REVOKED_TOMBSTONE_TTL_SECONDS),
        )
    except Exception as exc:
        logger.error(
            "Failed to atomically invalidate MCP grant cache for grant_id=%s (tombstone=%s): %s",
            grant_id,
            write_tombstone,
            type(exc).__name__,
        )
        raise GrantCachePurgeError(
            "Failed to invalidate grant cache after update/revocation"
        ) from exc


async def _write_revocation_tombstone_and_purge_cache(
    grant_id: str,
    *,
    min_version: int = 0,
) -> None:
    """Write revocation tombstone + version watermark and delete positive grant cache; fail loudly."""
    await _invalidate_grant_cache_atomic(
        grant_id,
        min_version=min_version,
        write_tombstone=True,
    )


async def _purge_grant_positive_cache_strict(
    grant_id: str,
    *,
    min_version: int = 0,
) -> None:
    """Advance grant version watermark and delete positive grant cache; fail loudly."""
    await _invalidate_grant_cache_atomic(
        grant_id,
        min_version=min_version,
        write_tombstone=False,
    )


def _grant_cache_key(grant_id: str) -> str:
    return f"dalton:mcp:grant:{grant_id}"


def _grant_version_cache_key(grant_id: str) -> str:
    return f"dalton:mcp:grant_ver:{grant_id}"


def _grant_revoked_cache_key(grant_id: str) -> str:
    return f"dalton:mcp:grant_revoked:{grant_id}"


def _authz_revoked_cache_key(authorization_id: str) -> str:
    return f"dalton:mcp:authz_revoked:{authorization_id}"


def _authreq_cache_key(req_id: str) -> str:
    return f"dalton:mcp:authreq:{req_id}"


def _code_cache_key(code: str) -> str:
    return f"dalton:mcp:code:{_sha256_hex(code)}"


def _code_used_cache_key(code: str) -> str:
    return f"dalton:mcp:code_used:{_sha256_hex(code)}"


def _cimd_cache_key(client_id: str) -> str:
    return f"dalton:mcp:cimd:{_sha256_hex(client_id)}"


# ---------------------------------------------------------------------------
# Anti-SSRF CIMD (Client ID Metadata Document) via src/server/utils/egress_guard.py
# ---------------------------------------------------------------------------


def _is_public_cimd_ip(ip_str: str) -> bool:
    """Verify ``ip_str`` is public via ``egress_guard.is_public_address`` and unconditionally reject 6to4/NAT64."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        # Unconditionally reject 6to4 (2002::/16) and NAT64 (64:ff9b::/96, 64:ff9b:1::/48)
        # regardless of whether the embedded IPv4 address appears public or private.
        if (
            addr in _SIXTOFOUR_NET
            or addr in _NAT64_WELL_KNOWN_NET
            or addr in _NAT64_LOCAL_NET
        ):
            return False
        if addr.ipv4_mapped is not None and not is_public_address(addr.ipv4_mapped):
            return False
    return is_public_address(addr)


def validate_cimd_url_syntax(client_id: str) -> tuple[str, int]:
    """Validate CIMD URL syntax (strictly HTTPS, port 443, no userinfo/fragment/internal host)."""
    if not isinstance(client_id, str) or len(client_id) > DCR_MAX_URI_CHARS:
        raise ValueError("Invalid CIMD client_id")
    if _CONTROL_CHAR_RE.search(client_id) or any(ch.isspace() for ch in client_id):
        raise ValueError("Invalid CIMD client_id")
    parsed = urlsplit(client_id)
    if parsed.scheme != "https":
        raise ValueError("CIMD client_id must use https://")
    if parsed.username or parsed.password:
        raise ValueError("CIMD client_id must not contain userinfo")
    if parsed.fragment:
        raise ValueError("CIMD client_id must not contain a fragment")
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise ValueError("CIMD client_id missing hostname")
    if (
        hostname == "localhost"
        or hostname.endswith(".localhost")
        or hostname.endswith(".local")
        or hostname.endswith(".internal")
    ):
        raise ValueError("CIMD hostname is not publicly routable")
    if not parsed.path or parsed.path == "/":
        raise ValueError("CIMD client_id must include a metadata document path")
    try:
        port = parsed.port or 443
    except ValueError as exc:
        raise ValueError("Invalid CIMD port") from exc
    if port != 443:
        raise ValueError("CIMD client_id must use standard HTTPS port 443")

    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        if not _is_public_cimd_ip(hostname):
            raise ValueError("CIMD literal IP address is not globally routable")
    return hostname, port


async def _enforce_cimd_rate_limit(client_ip: str | None) -> None:
    """Enforce per-IP CIMD fetch rate limit via Redis."""
    if not client_ip:
        return
    bucket = int(time.time() // CIMD_RATE_LIMIT_WINDOW_SECONDS)
    key = f"dalton:mcp:cimd:rl:{client_ip}:{bucket}"
    try:
        client = _require_redis_client()
        count = int(await client.incr(key))
        if count == 1:
            await client.expire(key, CIMD_RATE_LIMIT_WINDOW_SECONDS)
    except HTTPException:
        raise CimdRateLimitError("Metadata fetch rate-limit service unavailable", status_code=503)
    except Exception as exc:
        logger.warning("CIMD rate limit check failed: %s", type(exc).__name__)
        raise CimdRateLimitError("Metadata fetch rate-limit service unavailable", status_code=503) from exc
    if count > CIMD_RATE_LIMIT_PER_MINUTE:
        raise CimdRateLimitError("Too many client metadata requests", status_code=429)


async def fetch_cimd_metadata(
    client_id: str,
    *,
    caller_ip: str | None = None,
) -> dict[str, Any]:
    """Fetch and validate a CIMD JSON document with pinned-IP egress_guard SSRF protection.

    - Reuses ``egress_guard.pin_public_url`` to resolve DNS once, reject non-public IPs
      (including 6to4 / NAT64 embedding private IPv4), and connect directly to the pinned IP
      while restoring ``Host`` and TLS ``sni_hostname`` for certificate validation.
    - Enforces ``trust_env=False``, ``follow_redirects=False``, ``Accept-Encoding: identity``,
      pre-decompression raw byte cap, single overall deadline covering DNS + HTTP + body read,
      per-IP rate limit, and global concurrency cap.
    - Error descriptions never expose internal upstream HTTP status codes.
    """
    global _cimd_inflight_count
    hostname, _port = validate_cimd_url_syntax(client_id)

    # Check Redis cache first (1 hour TTL).
    cache_key = _cimd_cache_key(client_id)
    try:
        cache = get_cache_client()
        if (
            cache is not None
            and getattr(cache, "enabled", False)
            and getattr(cache, "client", None) is not None
        ):
            cached = await _redis_get_json(cache_key)
            if cached is not None and cached.get("client_id") == client_id:
                return cached
    except Exception:
        pass

    await _enforce_cimd_rate_limit(caller_ip)

    if _cimd_inflight_count >= CIMD_MAX_CONCURRENCY:
        raise CimdRateLimitError("Client metadata fetch concurrency limit reached", status_code=503)

    _cimd_inflight_count += 1
    chunks: list[bytes] = []
    total_bytes = 0
    try:
        async with asyncio.timeout(CIMD_FETCH_TIMEOUT_SECONDS):
            try:
                target = await pin_public_url(client_id, require_https=True)
            except EgressBlockedError as exc:
                raise ValueError("Client metadata host is not publicly reachable") from exc

            if not _is_public_cimd_ip(target.ip):
                raise ValueError("Client metadata host resolved to a non-public address")

            url_pinned, send_headers, extensions = target.pinned_kwargs(
                {
                    "Accept": "application/json",
                    "Accept-Encoding": "identity",
                }
            )
            timeout = httpx.Timeout(CIMD_FETCH_TIMEOUT_SECONDS)
            async with httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                async with client.stream(
                    "GET",
                    url_pinned,
                    headers=send_headers,
                    extensions=extensions,
                ) as resp:
                    if 300 <= resp.status_code < 400:
                        raise ValueError("Client metadata document redirects are not allowed")
                    if resp.status_code != 200:
                        raise ValueError("Failed to fetch client metadata document")

                    # Require identity encoding before reading so compressed bombs are refused pre-decompression.
                    content_encoding = (resp.headers.get("content-encoding") or "").strip().lower()
                    if content_encoding not in ("", "identity"):
                        raise ValueError("Client metadata document must not be compressed")

                    content_length = resp.headers.get("content-length")
                    if content_length is not None:
                        try:
                            if int(content_length) > CIMD_MAX_RESPONSE_BYTES:
                                raise ValueError("Client metadata document exceeds maximum size")
                        except ValueError as exc:
                            if "maximum size" in str(exc):
                                raise

                    async for chunk in resp.aiter_raw():
                        total_bytes += len(chunk)
                        if total_bytes > CIMD_MAX_RESPONSE_BYTES:
                            raise ValueError("Client metadata document exceeds maximum size")
                        chunks.append(chunk)
    except ValueError:
        raise
    except TimeoutError as exc:
        raise ValueError("Client metadata document request timed out") from exc
    except Exception as exc:
        raise ValueError("Failed to fetch client metadata document") from exc
    finally:
        _cimd_inflight_count = max(0, _cimd_inflight_count - 1)

    try:
        raw_doc = json.loads(b"".join(chunks).decode("utf-8"))
    except Exception as exc:
        raise ValueError("Client metadata document is not valid JSON") from exc

    if not isinstance(raw_doc, dict):
        raise ValueError("Client metadata document must be a JSON object")
    if raw_doc.get("client_id") != client_id:
        raise ValueError("Client metadata document client_id mismatch")

    raw_redirects = raw_doc.get("redirect_uris")
    if (
        not isinstance(raw_redirects, list)
        or not (1 <= len(raw_redirects) <= DCR_MAX_REDIRECT_URIS)
        or not all(isinstance(u, str) for u in raw_redirects)
    ):
        raise ValueError("Client metadata document has invalid redirect_uris")

    try:
        parsed = OAuthClientMetadata.model_validate(raw_doc)
    except Exception as exc:
        raise ValueError("Client metadata schema validation failed") from exc

    # Preserve exact validated raw strings (never Pydantic AnyUrl-normalized copies).
    redirect_uris = list(raw_redirects)
    for uri in redirect_uris:
        validate_redirect_uri_syntax(uri)

    auth_method = parsed.token_endpoint_auth_method or "none"
    if auth_method != "none":
        raise ValueError("CIMD client must use public PKCE auth method 'none'")

    result = {
        "client_id": client_id,
        "client_name": (parsed.client_name or hostname).strip()[:DCR_MAX_CLIENT_NAME_CHARS] or hostname,
        "client_uri": str(parsed.client_uri) if parsed.client_uri else None,
        "logo_uri": str(parsed.logo_uri) if parsed.logo_uri else None,
        "redirect_uris": redirect_uris,
        "token_endpoint_auth_method": "none",
        "client_secret_hash": None,
        "registration_source": "cimd",
    }

    try:
        cache = get_cache_client()
        if (
            cache is not None
            and getattr(cache, "enabled", False)
            and getattr(cache, "client", None) is not None
        ):
            await _redis_set_json(cache_key, result, CIMD_CACHE_TTL_SECONDS)
    except Exception:
        pass

    return result


# ---------------------------------------------------------------------------
# Database Persistence Helpers (Clients, Grants, Refresh Tokens)
# ---------------------------------------------------------------------------


async def _db_get_client(client_id: str) -> dict[str, Any] | None:
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT client_id, client_name, client_secret_hash,
                       token_endpoint_auth_method, redirect_uris,
                       grant_types, response_types, scope, registration_source, metadata
                FROM dalton_mcp_oauth_clients
                WHERE client_id = %s
                """,
                (client_id,),
            )
            row = await cur.fetchone()
    if row is None:
        return None
    meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    return {
        "client_id": str(row["client_id"]),
        "client_name": str(row["client_name"]),
        "client_secret_hash": row.get("client_secret_hash"),
        "token_endpoint_auth_method": str(row.get("token_endpoint_auth_method") or "none"),
        "redirect_uris": list(row.get("redirect_uris") or []),
        "grant_types": list(row.get("grant_types") or []),
        "response_types": list(row.get("response_types") or []),
        "client_uri": meta.get("client_uri"),
        "logo_uri": meta.get("logo_uri"),
        "registration_source": str(row.get("registration_source") or "dcr"),
    }


async def _db_insert_client(
    *,
    client_id: str,
    client_name: str,
    client_secret_hash: str | None,
    token_endpoint_auth_method: str,
    redirect_uris: list[str],
    grant_types: list[str],
    response_types: list[str],
    scope: str | None,
    metadata: dict[str, Any],
) -> None:
    async with get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO dalton_mcp_oauth_clients (
                    client_id, client_name, client_secret_hash,
                    token_endpoint_auth_method, redirect_uris,
                    grant_types, response_types, scope,
                    registration_source, metadata
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'dcr', %s)
                """,
                (
                    client_id,
                    client_name,
                    client_secret_hash,
                    token_endpoint_auth_method,
                    Json(redirect_uris),
                    Json(grant_types),
                    Json(response_types),
                    scope,
                    Json(metadata),
                ),
            )
        await conn.commit()


async def _db_upsert_active_grant(
    *,
    user_id: str,
    client_id: str,
    client_name: str,
    scopes: list[str],
    resource: str,
) -> tuple[str, bool, int]:
    """Reuse an active grant for ``(user_id, client_id)`` or create a new one inside an explicit transaction.

    Returns ``(grant_id, scopes_changed, version)``. When an existing grant's scopes change
    (e.g. narrowed on re-authorization), increments ``version`` and revokes all existing
    refresh tokens under that grant inside the same transaction so stale refresh tokens
    cannot mint wider-scope access tokens.
    """
    scopes_changed = False
    grant_version = 1
    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT id, scopes, resource, version
                    FROM dalton_mcp_oauth_grants
                    WHERE user_id = %s AND client_id = %s AND revoked_at IS NULL
                    ORDER BY created_at DESC
                    LIMIT 1
                    FOR UPDATE
                    """,
                    (user_id, client_id),
                )
                existing = await cur.fetchone()
                if existing is not None:
                    grant_id = str(existing["id"])
                    old_scopes = set(existing.get("scopes") or [])
                    new_scopes = set(scopes)
                    old_resource = str(existing.get("resource") or "")
                    cur_ver = int(existing.get("version") or 1)
                    if old_scopes != new_scopes:
                        scopes_changed = True
                        await cur.execute(
                            """
                            UPDATE dalton_mcp_oauth_refresh_tokens
                            SET revoked_at = COALESCE(revoked_at, NOW())
                            WHERE grant_id = %s
                            """,
                            (grant_id,),
                        )
                    next_ver = (
                        cur_ver + 1
                        if (scopes_changed or old_resource != resource)
                        else cur_ver
                    )
                    await cur.execute(
                        """
                        UPDATE dalton_mcp_oauth_grants
                        SET client_name = %s,
                            scopes = %s,
                            resource = %s,
                            version = %s,
                            updated_at = NOW()
                        WHERE id = %s
                        RETURNING version
                        """,
                        (client_name, scopes, resource, next_ver, grant_id),
                    )
                    ver_row = await cur.fetchone()
                    grant_version = int((ver_row or {}).get("version") or next_ver)
                else:
                    grant_id = str(uuid4())
                    grant_version = 1
                    await cur.execute(
                        """
                        INSERT INTO dalton_mcp_oauth_grants (
                            id, user_id, client_id, client_name, scopes, resource, version
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, 1)
                        """,
                        (grant_id, user_id, client_id, client_name, scopes, resource),
                    )
    return grant_id, scopes_changed, grant_version


async def _db_get_grant(grant_id: str) -> dict[str, Any] | None:
    try:
        parsed_id = str(UUID(str(grant_id)))
    except (ValueError, TypeError):
        return None
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT id, user_id, client_id, client_name, scopes, resource, version,
                       created_at, updated_at, last_used_at, revoked_at, revoked_reason
                FROM dalton_mcp_oauth_grants
                WHERE id = %s
                """,
                (parsed_id,),
            )
            row = await cur.fetchone()
    return dict(row) if row is not None else None


async def _db_list_active_grants_for_user(user_id: str) -> list[dict[str, Any]]:
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT id, user_id, client_id, client_name, scopes, resource, version,
                       created_at, updated_at, last_used_at
                FROM dalton_mcp_oauth_grants
                WHERE user_id = %s AND revoked_at IS NULL
                ORDER BY created_at DESC
                """,
                (user_id,),
            )
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def _db_touch_grant_last_used(
    grant_id: str,
    *,
    expected_version: int | None = None,
) -> bool:
    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                if expected_version is not None:
                    await cur.execute(
                        """
                        UPDATE dalton_mcp_oauth_grants
                        SET last_used_at = NOW(), updated_at = NOW()
                        WHERE id = %s AND revoked_at IS NULL AND version = %s
                        RETURNING id
                        """,
                        (grant_id, expected_version),
                    )
                    return (await cur.fetchone()) is not None
                await cur.execute(
                    """
                    UPDATE dalton_mcp_oauth_grants
                    SET last_used_at = NOW(), updated_at = NOW()
                    WHERE id = %s AND revoked_at IS NULL
                    RETURNING id
                    """,
                    (grant_id,),
                )
                return (await cur.fetchone()) is not None


async def revoke_mcp_grant(
    grant_id: str,
    *,
    reason: str = "user_revoked",
    expected_user_id: str | None = None,
) -> bool:
    """Revoke a grant and all of its refresh tokens inside an explicit transaction, write tombstone + version watermark, and purge cache.

    Raises ``GrantCachePurgeError`` if Redis tombstone/delete fails (never swallowed).
    """
    try:
        parsed_id = str(UUID(str(grant_id)))
    except (ValueError, TypeError):
        return False

    new_version = 0
    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                if expected_user_id is not None:
                    await cur.execute(
                        """
                        UPDATE dalton_mcp_oauth_grants
                        SET revoked_at = COALESCE(revoked_at, NOW()),
                            revoked_reason = COALESCE(revoked_reason, %s),
                            version = version + 1,
                            updated_at = NOW()
                        WHERE id = %s AND user_id = %s
                        RETURNING id, version
                        """,
                        (reason, parsed_id, expected_user_id),
                    )
                else:
                    await cur.execute(
                        """
                        UPDATE dalton_mcp_oauth_grants
                        SET revoked_at = COALESCE(revoked_at, NOW()),
                            revoked_reason = COALESCE(revoked_reason, %s),
                            version = version + 1,
                            updated_at = NOW()
                        WHERE id = %s
                        RETURNING id, version
                        """,
                        (reason, parsed_id),
                    )
                updated = await cur.fetchone()
                if updated is None:
                    return False
                new_version = int(updated.get("version") or 1)
                await cur.execute(
                    """
                    UPDATE dalton_mcp_oauth_refresh_tokens
                    SET revoked_at = COALESCE(revoked_at, NOW())
                    WHERE grant_id = %s
                    """,
                    (parsed_id,),
                )

    await _write_revocation_tombstone_and_purge_cache(parsed_id, min_version=new_version)
    logger.info("Revoked MCP OAuth grant grant_id=%s reason=%s", parsed_id, reason)
    return True


async def _db_revoke_authorization_refresh_tokens(
    grant_id: str,
    authorization_id: str,
) -> bool:
    """Lock the parent grant row then revoke all refresh tokens for ``(grant_id, authorization_id)``."""
    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                # Lock order matches rotation and grant revocation: grant row first, then refresh tokens.
                await cur.execute(
                    "SELECT id FROM dalton_mcp_oauth_grants WHERE id = %s FOR UPDATE",
                    (grant_id,),
                )
                grant_row = await cur.fetchone()
                if grant_row is None:
                    return False
                await cur.execute(
                    """
                    UPDATE dalton_mcp_oauth_refresh_tokens
                    SET revoked_at = COALESCE(revoked_at, NOW())
                    WHERE grant_id = %s AND authorization_id = %s
                    """,
                    (grant_id, authorization_id),
                )
    return True


async def revoke_mcp_authorization(
    grant_id: str,
    authorization_id: str,
    *,
    reason: str = "auth_code_reuse",
) -> bool:
    """Revoke tokens minted by one authorization flow (``authorization_id``) without revoking sibling sessions.

    Writes the Redis revocation marker ``dalton:mcp:authz_revoked:{aid}`` first
    (TTL = ``AUTHZ_REVOKED_TTL_SECONDS``), then locks the grant row
    and revokes all refresh tokens tagged with ``authorization_id``, then writes the
    marker again so it outlives any access token a concurrent rotation signed. Falls back
    to ``revoke_mcp_grant`` on any Redis/DB failure or malformed ``authorization_id``.
    """
    try:
        parsed_grant_id = str(UUID(str(grant_id)))
    except (ValueError, TypeError):
        return False

    try:
        parsed_authz_id = str(UUID(str(authorization_id)))
    except (ValueError, TypeError):
        logger.warning(
            "Invalid authorization_id on MCP authz revoke for grant_id=%s; falling back to grant revoke",
            parsed_grant_id,
        )
        return await revoke_mcp_grant(parsed_grant_id, reason=reason)

    try:
        client = _require_redis_client()
        await client.setex(
            _authz_revoked_cache_key(parsed_authz_id),
            AUTHZ_REVOKED_TTL_SECONDS,
            "1",
        )
    except Exception as exc:
        logger.warning(
            "Failed to write MCP authz revocation key for grant_id=%s authorization_id=%s (%s); "
            "falling back to full grant revoke",
            parsed_grant_id,
            parsed_authz_id,
            type(exc).__name__,
        )
        return await revoke_mcp_grant(parsed_grant_id, reason=reason)

    try:
        revoked = await _db_revoke_authorization_refresh_tokens(
            parsed_grant_id, parsed_authz_id
        )
    except Exception as exc:
        logger.warning(
            "Failed to revoke MCP refresh tokens for grant_id=%s authorization_id=%s (%s); "
            "falling back to full grant revoke",
            parsed_grant_id,
            parsed_authz_id,
            type(exc).__name__,
        )
        return await revoke_mcp_grant(parsed_grant_id, reason=reason)

    # A rotation that held the grant lock signed its access token before this commit,
    # so writing the key again now covers that token's whole lifetime.
    try:
        await client.setex(
            _authz_revoked_cache_key(parsed_authz_id),
            AUTHZ_REVOKED_TTL_SECONDS,
            "1",
        )
    except Exception as exc:
        logger.warning(
            "Failed to refresh MCP authz revocation key for grant_id=%s authorization_id=%s (%s); "
            "falling back to full grant revoke",
            parsed_grant_id,
            parsed_authz_id,
            type(exc).__name__,
        )
        return await revoke_mcp_grant(parsed_grant_id, reason=reason)

    logger.info(
        "Revoked MCP OAuth authorization grant_id=%s authorization_id=%s reason=%s",
        parsed_grant_id,
        parsed_authz_id,
        reason,
    )
    return revoked


async def _db_create_refresh_token(
    *,
    grant_id: str,
    user_id: str,
    client_id: str,
    scopes: list[str],
    resource: str,
    expected_grant_version: int | None = None,
    authorization_id: str | None = None,
) -> tuple[str, str]:
    """Mint and persist a new opaque refresh token serialized against grant updates via ``SELECT FOR UPDATE``.

    Locks the parent grant row inside ``conn.transaction()`` and verifies it is still
    unrevoked, matches ``expected_grant_version`` (if provided), and still permits
    ``scopes`` before inserting the refresh token. Raises ``GrantVersionMismatchError``
    if a concurrent scope narrowing or revocation happened.
    """
    rt_id = str(uuid4())
    raw_token = f"dl_rt_{secrets.token_urlsafe(32)}"
    token_hash = _sha256_hex(raw_token)
    expires_at = datetime.now(timezone.utc) + timedelta(days=REFRESH_TOKEN_TTL_DAYS)
    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT id, scopes, resource, version, revoked_at
                    FROM dalton_mcp_oauth_grants
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (grant_id,),
                )
                grant_row = await cur.fetchone()
                if grant_row is None or grant_row.get("revoked_at") is not None:
                    raise GrantVersionMismatchError("Grant was revoked before refresh token creation")
                cur_ver = int(grant_row.get("version") or 1)
                if expected_grant_version is not None and cur_ver != expected_grant_version:
                    raise GrantVersionMismatchError("Grant version changed before refresh token creation")
                current_scopes = list(grant_row.get("scopes") or [])
                if not set(scopes).issubset(set(current_scopes)):
                    raise GrantVersionMismatchError("Grant scopes narrowed before refresh token creation")
                if str(grant_row.get("resource") or "") != resource:
                    raise GrantVersionMismatchError("Grant resource changed before refresh token creation")

                await cur.execute(
                    """
                    INSERT INTO dalton_mcp_oauth_refresh_tokens (
                        id, grant_id, user_id, client_id, token_hash,
                        scopes, resource, expires_at, authorization_id
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        rt_id,
                        grant_id,
                        user_id,
                        client_id,
                        token_hash,
                        scopes,
                        resource,
                        expires_at,
                        authorization_id or None,
                    ),
                )
                await cur.execute(
                    """
                    UPDATE dalton_mcp_oauth_grants
                    SET last_used_at = NOW(), updated_at = NOW()
                    WHERE id = %s
                    """,
                    (grant_id,),
                )
    return rt_id, raw_token


async def _db_rotate_refresh_token(
    *,
    raw_token: str,
    client_id: str,
    expected_resource: str,
    pre_commit_check: Callable[[str, str, list[str], str, Any, str | None], Awaitable[str]],
) -> tuple[str, dict[str, Any]]:
    """Atomically validate & rotate a refresh token inside an explicit PostgreSQL transaction.

    Uses ``async with conn.transaction():`` (critical because the shared pool uses
    ``autocommit=True``) so the grant row lock, then ``SELECT ... FOR UPDATE OF rt``, hold across
    the entire read-check-rotate cycle and concurrent redemptions serialize cleanly.

    ``pre_commit_check(user_id, grant_id, scopes, resource, conn, authorization_id)`` runs BEFORE
    consuming the old refresh token or committing, using the SAME transaction connection ``conn``
    for live member status checks. If it raises (e.g. 503 ``GrantCheckUnavailableError``
    or signing error), ``conn.transaction()`` rolls back automatically so the old refresh
    token stays unused and a client retry is NOT treated as replay.
    """
    token_hash = _sha256_hex(raw_token)
    now = datetime.now(timezone.utc)
    revoked_grant_id: str | None = None
    revoked_grant_version: int = 0
    revoked_reason: str = "refresh_token_reuse"

    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                # Lock order everywhere: grant row first, then its refresh tokens. Revocation and
                # scope narrowing lock the grant before updating refresh tokens, so taking the
                # grant lock first here keeps rotation from deadlocking against them.
                await cur.execute(
                    "SELECT grant_id FROM dalton_mcp_oauth_refresh_tokens WHERE token_hash = %s",
                    (token_hash,),
                )
                pre = await cur.fetchone()
                if pre is None:
                    return "invalid", {}
                await cur.execute(
                    "SELECT id FROM dalton_mcp_oauth_grants WHERE id = %s FOR UPDATE",
                    (pre["grant_id"],),
                )
                await cur.execute(
                    """
                    SELECT rt.id, rt.grant_id, rt.user_id, rt.client_id, rt.scopes,
                           rt.resource, rt.expires_at, rt.used_at, rt.replaced_by_id,
                           rt.revoked_at, rt.authorization_id,
                           g.revoked_at AS grant_revoked_at,
                           g.scopes AS grant_scopes,
                           g.version AS grant_version
                    FROM dalton_mcp_oauth_refresh_tokens rt
                    JOIN dalton_mcp_oauth_grants g ON g.id = rt.grant_id
                    WHERE rt.token_hash = %s
                    FOR UPDATE OF rt
                    """,
                    (token_hash,),
                )
                row = await cur.fetchone()
                if row is None:
                    return "invalid", {}

                grant_id = str(row["grant_id"])
                if str(row["client_id"]) != client_id:
                    return "invalid", {}

                # Replay detection: a refresh token that was already rotated is reused -> revoke entire grant!
                if row.get("used_at") is not None or row.get("replaced_by_id") is not None:
                    await cur.execute(
                        """
                        UPDATE dalton_mcp_oauth_grants
                        SET revoked_at = COALESCE(revoked_at, NOW()),
                            revoked_reason = 'refresh_token_reuse',
                            version = version + 1,
                            updated_at = NOW()
                        WHERE id = %s
                        RETURNING version
                        """,
                        (grant_id,),
                    )
                    ver_row = await cur.fetchone()
                    revoked_grant_version = int((ver_row or {}).get("version") or 1)
                    await cur.execute(
                        """
                        UPDATE dalton_mcp_oauth_refresh_tokens
                        SET revoked_at = COALESCE(revoked_at, NOW())
                        WHERE grant_id = %s
                        """,
                        (grant_id,),
                    )
                    revoked_grant_id = grant_id
                else:
                    if (
                        row.get("revoked_at") is not None
                        or row.get("grant_revoked_at") is not None
                        or row["expires_at"] <= now
                    ):
                        return "invalid", {}

                    if expected_resource and str(row["resource"]) != expected_resource:
                        return "invalid", {}

                    rt_scopes = list(row.get("scopes") or [])
                    grant_scopes = list(row.get("grant_scopes") or [])
                    if not set(rt_scopes).issubset(set(grant_scopes)):
                        return "invalid", {}

                    resource = str(row["resource"])
                    user_id = str(row["user_id"])
                    raw_aid = row.get("authorization_id")
                    authorization_id = str(raw_aid) if raw_aid is not None else None

                    # Run removal ledger + member check (on the SAME transaction conn)
                    # + access token minting BEFORE mutating/consuming the old refresh token.
                    try:
                        from src.dalton.services.member_removal_state import (
                            is_user_access_revoked,
                        )

                        try:
                            ledger_revoked = await is_user_access_revoked(
                                user_id, conn=conn, bypass_cache=True
                            )
                        except Exception as exc:
                            raise GrantCheckUnavailableError(
                                "Member removal status lookup failed"
                            ) from exc
                        if ledger_revoked:
                            raise PermissionError("member_removed")
                        access_token = await pre_commit_check(
                            user_id, grant_id, rt_scopes, resource, conn, authorization_id
                        )
                    except PermissionError:
                        # Member confirmed removed -> revoke grant cleanly in same transaction.
                        await cur.execute(
                            """
                            UPDATE dalton_mcp_oauth_grants
                            SET revoked_at = COALESCE(revoked_at, NOW()),
                                revoked_reason = 'member_removed',
                                version = version + 1,
                                updated_at = NOW()
                            WHERE id = %s
                            RETURNING version
                            """,
                            (grant_id,),
                        )
                        ver_row = await cur.fetchone()
                        revoked_grant_version = int((ver_row or {}).get("version") or 1)
                        await cur.execute(
                            """
                            UPDATE dalton_mcp_oauth_refresh_tokens
                            SET revoked_at = COALESCE(revoked_at, NOW())
                            WHERE grant_id = %s
                            """,
                            (grant_id,),
                        )
                        revoked_grant_id = grant_id
                        revoked_reason = "member_removed"
                    else:
                        new_rt_id = str(uuid4())
                        new_raw_token = f"dl_rt_{secrets.token_urlsafe(32)}"
                        new_hash = _sha256_hex(new_raw_token)
                        new_expires = now + timedelta(days=REFRESH_TOKEN_TTL_DAYS)

                        await cur.execute(
                            """
                            INSERT INTO dalton_mcp_oauth_refresh_tokens (
                                id, grant_id, user_id, client_id, token_hash,
                                scopes, resource, expires_at, authorization_id
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                            """,
                            (
                                new_rt_id,
                                grant_id,
                                user_id,
                                client_id,
                                new_hash,
                                rt_scopes,
                                resource,
                                new_expires,
                                authorization_id,
                            ),
                        )
                        await cur.execute(
                            """
                            UPDATE dalton_mcp_oauth_refresh_tokens
                            SET used_at = NOW(), replaced_by_id = %s
                            WHERE id = %s
                            """,
                            (new_rt_id, str(row["id"])),
                        )
                        await cur.execute(
                            """
                            UPDATE dalton_mcp_oauth_grants
                            SET last_used_at = NOW(), updated_at = NOW()
                            WHERE id = %s
                            """,
                            (grant_id,),
                        )
                        return "ok", {
                            "grant_id": grant_id,
                            "user_id": user_id,
                            "scopes": rt_scopes,
                            "resource": resource,
                            "access_token": access_token,
                            "new_refresh_token": new_raw_token,
                        }

    if revoked_grant_id is not None:
        try:
            await _write_revocation_tombstone_and_purge_cache(
                revoked_grant_id, min_version=revoked_grant_version
            )
        except GrantCachePurgeError:
            pass
        if revoked_reason == "refresh_token_reuse":
            logger.warning(
                "MCP refresh token reuse detected; revoked entire grant_id=%s",
                revoked_grant_id,
            )
            return "reused", {"grant_id": revoked_grant_id}
        return "invalid", {}

    return "invalid", {}


async def _db_find_refresh_token_owner(raw_token: str) -> tuple[str, str] | None:
    """Return ``(grant_id, client_id)`` for ``raw_token``, or ``None`` if not found."""
    token_hash = _sha256_hex(raw_token)
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT grant_id, client_id
                FROM dalton_mcp_oauth_refresh_tokens
                WHERE token_hash = %s
                """,
                (token_hash,),
            )
            row = await cur.fetchone()
    if row is None:
        return None
    return str(row["grant_id"]), str(row["client_id"])


# ---------------------------------------------------------------------------
# Access Token Minting, Dedicated `/mcp` Verifier & Grant Liveness Check
# ---------------------------------------------------------------------------


def mint_access_token(
    *,
    user_id: str,
    client_id: str,
    grant_id: str,
    scopes: list[str],
    resource: str | None = None,
    issuer: str | None = None,
    authorization_id: str | None = None,
) -> str:
    """Mint a signed RS256 OAuth 2.1 access token (`typ=at+jwt`, TTL 3600s)."""
    private_key, kid, _ = load_signing_key()
    iss = (issuer or get_mcp_public_base_url()).rstrip("/")
    aud = resource or get_mcp_resource_url()
    if not iss or not aud:
        raise RuntimeError("HTTPS DALTON_PUBLIC_URL must be configured to mint MCP access tokens")
    now = int(time.time())
    resource_scopes = [s for s in scopes if s in _RESOURCE_SCOPE_SET]
    payload: dict[str, Any] = {
        "iss": iss,
        "aud": aud,
        "sub": user_id,
        "client_id": client_id,
        "scope": " ".join(resource_scopes),
        "sid": str(grant_id),
        "jti": str(uuid4()),
        "iat": now,
        "exp": now + ACCESS_TOKEN_TTL_SECONDS,
    }
    if authorization_id:
        payload["aid"] = str(authorization_id)
    return jwt.encode(
        payload,
        private_key,
        algorithm="RS256",
        headers={"typ": "at+jwt", "kid": kid},
    )


async def _check_member_active(
    user_id: str,
    *,
    conn: Any = None,
) -> tuple[bool, str | None]:
    """Check whether ``user_id`` is an active team member (allowing single-user OSS mode)."""
    if is_dalton_single_user_oss_mode():
        return True, None
    try:
        from src.dalton.services.member_removal_state import is_user_access_revoked

        revoked = (
            await is_user_access_revoked(user_id, conn=conn, bypass_cache=True)
            if conn is not None
            else await is_user_access_revoked(user_id, bypass_cache=True)
        )
    except Exception as exc:
        raise GrantCheckUnavailableError("Member removal status lookup failed") from exc
    if revoked:
        return False, "member_removed"
    status = (
        await check_team_member_status_live(user_id, conn=conn)
        if conn is not None
        else await check_team_member_status_live(user_id)
    )
    if status == "active":
        return True, None
    if status == "lookup_error":
        raise GrantCheckUnavailableError("Member status lookup failed")
    return False, "member_removed"


def _scopes_subset_ok(
    token_scopes: tuple[str, ...] | list[str] | None,
    grant_scopes: list[str] | tuple[str, ...],
) -> bool:
    if token_scopes is None:
        return True
    grant_resource = {s for s in grant_scopes if s in _RESOURCE_SCOPE_SET}
    return set(token_scopes).issubset(grant_resource)


async def verify_mcp_grant_active(
    user_id: str,
    sid: str,
    *,
    token_scopes: tuple[str, ...] | list[str] | None = None,
) -> tuple[bool, str | None, tuple[str, ...]]:
    """Verify MCP OAuth grant ``sid`` is unrevoked, ``user_id`` active, and scopes valid.

    - Checks revocation tombstone (`dalton:mcp:grant_revoked:{sid}`) and version watermark
      (`dalton:mcp:grant_ver:{sid}`) FIRST.
    - Caches active grant WITH its ``scopes`` and ``version`` (`dalton:mcp:grant:{sid}`, TTL 30s).
    - Re-reads ``revoked_at``, ``scopes``, and ``version`` from DB, then backfills Redis in a
      single atomic Lua script that checks BOTH the version watermark and revocation tombstone
      simultaneously so neither stale scopes nor revoked grants can be written back.
    - Enforces ``token_scopes ⊆ current grant scopes`` (re-auth scope narrowing immediately
      invalidates wider older access tokens).
    """
    cache_key = _grant_cache_key(sid)
    ver_key = _grant_version_cache_key(sid)
    tombstone_key = _grant_revoked_cache_key(sid)
    cache = None
    try:
        cache = get_cache_client()
        if (
            cache is not None
            and getattr(cache, "enabled", False)
            and getattr(cache, "client", None) is not None
        ):
            tombstone = await cache.client.get(tombstone_key)
            if tombstone is not None:
                return False, "grant_revoked", ()
            raw_min_ver = await cache.client.get(ver_key)
            min_ver = 0
            if raw_min_ver is not None:
                if isinstance(raw_min_ver, (bytes, bytearray)):
                    raw_min_ver = raw_min_ver.decode("utf-8")
                try:
                    min_ver = int(raw_min_ver)
                except ValueError:
                    min_ver = 0
            cached = await _redis_get_json(cache_key)
            if isinstance(cached, dict) and cached.get("active") is True:
                cached_ver = int(cached.get("version") or 0)
                if cached_ver >= min_ver:
                    if cached.get("user_id") != user_id:
                        return False, "subject_mismatch", ()
                    cached_scopes = cached.get("scopes")
                    if isinstance(cached_scopes, list):
                        if not _scopes_subset_ok(token_scopes, cached_scopes):
                            return False, "scope_narrowed", ()
                        eff = tuple(s for s in cached_scopes if s in _RESOURCE_SCOPE_SET)
                        return True, None, eff
    except Exception:
        # Fall through to live DB check if Redis is momentarily unavailable.
        pass

    try:
        grant = await _db_get_grant(sid)
    except Exception as exc:
        logger.warning(
            "MCP grant liveness DB lookup failed for grant_id=%s: %s",
            sid,
            type(exc).__name__,
        )
        raise GrantCheckUnavailableError("Grant liveness check unavailable") from exc

    if grant is None:
        return False, "grant_not_found", ()
    if str(grant.get("user_id") or "") != user_id:
        return False, "subject_mismatch", ()
    if grant.get("revoked_at") is not None:
        return False, "grant_revoked", ()

    grant_version = int(grant.get("version") or 1)
    grant_scopes = [str(s) for s in (grant.get("scopes") or [])]
    if not _scopes_subset_ok(token_scopes, grant_scopes):
        return False, "scope_narrowed", ()

    member_ok, member_reason = await _check_member_active(user_id)
    if not member_ok:
        return False, member_reason, ()

    # Double-read guard before atomic Redis backfill: re-verify revoked_at, scopes, and version.
    try:
        fresh = await _db_get_grant(sid)
    except Exception as exc:
        logger.warning(
            "MCP grant double-read failed for grant_id=%s: %s",
            sid,
            type(exc).__name__,
        )
        raise GrantCheckUnavailableError("Grant liveness check unavailable") from exc

    if fresh is None or fresh.get("revoked_at") is not None:
        return False, "grant_revoked", ()
    fresh_version = int(fresh.get("version") or 1)
    fresh_scopes = [str(s) for s in (fresh.get("scopes") or [])]
    if not _scopes_subset_ok(token_scopes, fresh_scopes):
        return False, "scope_narrowed", ()

    if fresh_version == grant_version and set(fresh_scopes) == set(grant_scopes):
        try:
            if (
                cache is not None
                and getattr(cache, "enabled", False)
                and getattr(cache, "client", None) is not None
                and callable(getattr(cache.client, "eval", None))
            ):
                payload_json = json.dumps(
                    {
                        "active": True,
                        "user_id": user_id,
                        "scopes": sorted(fresh_scopes),
                        "version": fresh_version,
                    },
                    separators=(",", ":"),
                )
                backfill_res = await cache.client.eval(
                    _BACKFILL_GRANT_CACHE_LUA,
                    3,
                    cache_key,
                    ver_key,
                    tombstone_key,
                    str(fresh_version),
                    str(GRANT_LIVENESS_CACHE_TTL_SECONDS),
                    payload_json,
                )
                if isinstance(backfill_res, (bytes, bytearray)):
                    backfill_res = backfill_res.decode("utf-8")
                if backfill_res == "revoked":
                    return False, "grant_revoked", ()
                if backfill_res == "stale":
                    # A newer grant version was committed concurrently; re-read DB without caching stale state.
                    latest = await _db_get_grant(sid)
                    if latest is None or latest.get("revoked_at") is not None:
                        return False, "grant_revoked", ()
                    latest_scopes = [str(s) for s in (latest.get("scopes") or [])]
                    if not _scopes_subset_ok(token_scopes, latest_scopes):
                        return False, "scope_narrowed", ()
                    fresh_scopes = latest_scopes
        except Exception:
            pass

    eff_scopes = tuple(s for s in fresh_scopes if s in _RESOURCE_SCOPE_SET)
    return True, None, eff_scopes


async def _is_authorization_revoked(authorization_id: str) -> bool:
    """Return True if Redis holds an authorization-level revocation marker for ``authorization_id``.

    Treats Redis unavailability / read errors as not revoked (with a warning log),
    matching the fail-through behavior of grant tombstone reads.
    """
    try:
        client = _require_redis_client()
        revoked = await client.get(_authz_revoked_cache_key(authorization_id))
        return revoked is not None
    except Exception as exc:
        logger.warning(
            "MCP authz revocation check failed for authorization_id=%s (%s); treating as not revoked",
            authorization_id,
            type(exc).__name__,
        )
        return False


async def verify_mcp_access_token(token: str) -> OAuthPrincipal:
    """Verify an access token exclusively for ``/mcp`` using local gateway keys and grant checks.

    - Never reads or mutates upstream ``oauth_resource._signing_keys`` or ``OAUTH_RESOURCE_*``.
    - Enforces exact ``iss == https://<host>`` and exact ``aud == https://<host>/mcp``.
    - Always runs local ``sid`` grant liveness + scope-subset + active-member checks.
    - When ``PLATFORM_SERVICE_URL`` is also configured, applies platform consent check
      strictly as an *additional* tightening check (never replacing local ``sid`` checks).
    """
    def _unauth(msg: str) -> HTTPException:
        return HTTPException(
            status_code=401,
            detail=msg,
            headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
        )

    expected_issuer = get_mcp_public_base_url()
    expected_audience = get_mcp_resource_url()
    if not expected_issuer or not expected_audience:
        raise HTTPException(status_code=503, detail="MCP gateway HTTPS public URL not configured")

    try:
        header = jwt.get_unverified_header(token)
    except jwt.InvalidTokenError:
        raise _unauth("Invalid token")
    kid = header.get("kid")
    if header.get("alg") != "RS256" or not isinstance(kid, str) or not kid:
        raise _unauth("Invalid token")

    local_keys = get_local_verification_keys()
    signing_key = local_keys.get(kid)
    if signing_key is None:
        raise _unauth("Invalid token")

    try:
        claims = jwt.decode(
            token,
            signing_key,
            algorithms=["RS256"],
            issuer=expected_issuer,
            audience=expected_audience,
            leeway=_LEEWAY_SECONDS,
            options={"require": ["iss", "aud", "sub", "exp", "iat", "sid"]},
        )
    except jwt.ExpiredSignatureError:
        raise _unauth("Token expired")
    except jwt.InvalidTokenError:
        raise _unauth("Invalid token")

    # Enforce strict single-audience binding to the exact MCP resource URL.
    raw_aud = claims.get("aud")
    if isinstance(raw_aud, str):
        if raw_aud != expected_audience:
            raise _unauth("Invalid token audience")
    elif isinstance(raw_aud, list):
        if raw_aud != [expected_audience]:
            raise _unauth("Invalid token audience")
    else:
        raise _unauth("Invalid token audience")

    user_id = claims.get("sub")
    sid = claims.get("sid")
    client_id = claims.get("client_id")
    if not isinstance(user_id, str) or not user_id:
        raise _unauth("Invalid token")
    if not isinstance(sid, str) or not sid:
        raise _unauth("Token missing sid claim")
    client_id_str = client_id if isinstance(client_id, str) and client_id else None

    raw_aid = claims.get("aid")
    if raw_aid is not None:
        if not isinstance(raw_aid, str) or not raw_aid:
            raise _unauth("Invalid token")
        if await _is_authorization_revoked(raw_aid):
            raise _unauth("authorization_revoked")

    raw_scope = claims.get("scope")
    token_scopes = tuple(raw_scope.split()) if isinstance(raw_scope, str) else ()

    # Mandatory local sid liveness + scope-subset + active-member check.
    try:
        active, reason, grant_scopes = await verify_mcp_grant_active(
            user_id, sid, token_scopes=token_scopes
        )
    except GrantCheckUnavailableError:
        raise oauth_resource._consent_unavailable()
    if not active:
        raise _unauth(reason or "inactive")

    effective_scopes = tuple(s for s in token_scopes if s in grant_scopes)

    # Platform consent check (when configured) can only further tighten, never bypass local check.
    if oauth_resource.consent_check_enabled():
        decision = await oauth_resource._consent_decision(
            user_id, sid, client_id_str, expected_audience
        )
        if not decision["active"]:
            raise _unauth(decision.get("reason") or "inactive")
        platform_scopes = set(decision["scopes"])
        effective_scopes = tuple(s for s in effective_scopes if s in platform_scopes)

    return OAuthPrincipal(
        user_id=user_id,
        client_id=client_id_str,
        sid=sid,
        audience=expected_audience,
        scopes=effective_scopes,
    )


# ---------------------------------------------------------------------------
# Client Resolution, Client Authentication & DCR Rate Limits
# ---------------------------------------------------------------------------


async def _resolve_client(
    client_id: str,
    *,
    caller_ip: str | None = None,
) -> dict[str, Any]:
    """Resolve an OAuth client via CIMD (``https://``) or DCR DB lookup."""
    cid = (client_id or "").strip()
    if not cid:
        raise ValueError("Missing client_id")
    if cid.startswith(("https://", "http://")):
        return await fetch_cimd_metadata(cid, caller_ip=caller_ip)
    row = await _db_get_client(cid)
    if row is None:
        raise ValueError("Unknown client_id")
    return row


def _extract_basic_auth(request: Request) -> tuple[str | None, str | None]:
    auth = request.headers.get("authorization") or ""
    if not auth.lower().startswith("basic "):
        return None, None
    b64 = auth[6:].strip()
    try:
        decoded = base64.b64decode(b64).decode("utf-8")
    except Exception:
        return None, None
    if ":" not in decoded:
        return None, None
    cid, secret = decoded.split(":", 1)
    return cid, secret


async def _authenticate_client_for_token_or_revoke(
    *,
    client_id: str,
    client_secret: str,
    caller_ip: str | None = None,
) -> dict[str, Any]:
    """Resolve and verify client credentials according to registered ``token_endpoint_auth_method``."""
    cid = (client_id or "").strip()
    if not cid:
        raise HTTPException(status_code=401, detail="Missing client_id")
    if cid.startswith(("https://", "http://")):
        try:
            return await fetch_cimd_metadata(cid, caller_ip=caller_ip)
        except CimdRateLimitError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

    client_row = await _db_get_client(cid)
    if client_row is None:
        raise HTTPException(status_code=401, detail="Unknown client_id")
    if client_row["token_endpoint_auth_method"] == "client_secret_post":
        expected_hash = client_row.get("client_secret_hash") or ""
        if not client_secret or not hmac.compare_digest(_sha256_hex(client_secret), expected_hash):
            raise HTTPException(status_code=401, detail="Invalid client credentials")
    return client_row


async def _enforce_dcr_ip_rate_limit(request: Request) -> None:
    """Enforce per-IP hourly DCR limit using the trusted-proxy-aware real client IP."""
    ip = extract_client_ip(request)
    bucket = int(time.time() // DCR_RATE_LIMIT_WINDOW_SECONDS)
    ip_key = f"dalton:mcp:dcr:rl:{ip}:{bucket}"
    client = _require_redis_client()
    try:
        ip_count = int(await client.incr(ip_key))
        if ip_count == 1:
            await client.expire(ip_key, DCR_RATE_LIMIT_WINDOW_SECONDS)
        if ip_count > DCR_RATE_LIMIT_PER_HOUR:
            raise HTTPException(
                status_code=429,
                detail="Too many client registrations from this IP; try again later",
            )
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("DCR per-IP rate limit check failed: %s", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail="Rate limit service unavailable",
        ) from exc


async def _enforce_dcr_global_budget() -> None:
    """Deduct from global hourly DCR registration budget AFTER metadata validation passes."""
    bucket = int(time.time() // DCR_RATE_LIMIT_WINDOW_SECONDS)
    global_key = f"dalton:mcp:dcr:global:{bucket}"
    client = _require_redis_client()
    try:
        global_count = int(await client.incr(global_key))
        if global_count == 1:
            await client.expire(global_key, DCR_RATE_LIMIT_WINDOW_SECONDS)
        if global_count > DCR_GLOBAL_RATE_LIMIT_PER_HOUR:
            raise HTTPException(
                status_code=429,
                detail="Global client registration budget exceeded; try again later",
            )
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("DCR global budget check failed: %s", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail="Rate limit service unavailable",
        ) from exc


async def _read_bounded_raw_body(request: Request, *, max_bytes: int) -> bytes:
    """Stream request body up to ``max_bytes`` BEFORE parsing to block oversized payloads."""
    cl = request.headers.get("content-length")
    if cl is not None:
        try:
            if int(cl) > max_bytes:
                raise HTTPException(status_code=413, detail="Request body too large")
        except ValueError:
            pass

    chunks: list[bytes] = []
    seen = 0
    async for chunk in request.stream():
        seen += len(chunk)
        if seen > max_bytes:
            raise HTTPException(status_code=413, detail="Request body too large")
        chunks.append(chunk)
    return b"".join(chunks)


async def _read_bounded_json_body(request: Request, *, max_bytes: int) -> dict[str, Any]:
    """Read request body up to ``max_bytes`` BEFORE JSON parsing to block oversized payloads."""
    raw_bytes = await _read_bounded_raw_body(request, max_bytes=max_bytes)
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=400, detail="Expected JSON object")
    return parsed


async def _read_bounded_oauth_params(
    request: Request,
    *,
    max_bytes: int = TOKEN_MAX_BODY_BYTES,
) -> dict[str, str]:
    """Stream-bound ``/token`` and ``/revoke`` bodies before parsing standard form or JSON."""
    raw_bytes = await _read_bounded_raw_body(request, max_bytes=max_bytes)
    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        try:
            raw_json = json.loads(raw_bytes.decode("utf-8")) if raw_bytes else {}
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
        if not isinstance(raw_json, dict):
            raise HTTPException(status_code=400, detail="Expected JSON object")
        return {str(k): str(v) for k, v in raw_json.items() if v is not None}

    if "multipart/form-data" in content_type:
        async def _single_chunk():
            yield raw_bytes

        try:
            parser = MultiPartParser(request.headers, _single_chunk())
            form = await parser.parse()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid multipart form body") from exc
        return {str(k): str(v) for k, v in form.items()}

    # Standard RFC 6749 application/x-www-form-urlencoded (and empty/default form bodies).
    try:
        decoded = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=400, detail="Invalid UTF-8 form body") from exc
    return {str(k): str(v) for k, v in parse_qsl(decoded, keep_blank_values=True)}


def _require_interactive_user_session(request: Request, user_id: str) -> str:
    if "x-service-token" in request.headers:
        raise HTTPException(status_code=403, detail="Interactive session required")
    auth_header = request.headers.get("authorization") or ""
    scheme, _, bearer_val = auth_header.partition(" ")
    if scheme.lower() == "bearer" and bearer_val.strip().startswith("dmcp_"):
        raise HTTPException(status_code=401, detail="MCP gateway tokens are only valid on /mcp")
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict):
        caller = caller_of(scope)
        if caller is not None and caller.auth != "session":
            raise HTTPException(status_code=403, detail="Interactive session required")
    if is_company_system_user(user_id) or is_holder(user_id):
        raise HTTPException(status_code=403, detail="Interactive session required")
    return user_id


def _ensure_gateway_enabled() -> None:
    if not has_capability(CapabilityId.MCP_GATEWAY):
        raise HTTPException(status_code=404, detail="Not Found")


def _require_https_public_base_url() -> str:
    try:
        return validate_mcp_public_base_url()
    except ValueError as exc:
        raise HTTPException(
            status_code=503,
            detail="MCP gateway requires an https:// DALTON_PUBLIC_URL",
        ) from exc


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------


class ConsentDecisionRequest(BaseModel):
    decision: Literal["approve", "deny"]
    approved_scopes: list[str] | None = Field(default=None)


# ---------------------------------------------------------------------------
# FastAPI Routers
# ---------------------------------------------------------------------------


def build_oauth_router() -> APIRouter:
    """Build the OAuth 2.1 discovery, DCR, authorize, consent, token, revoke, and grants router."""
    router = APIRouter()

    # 1. RFC 9728 Protected Resource Metadata (root + /mcp suffix)
    @router.get("/.well-known/oauth-protected-resource")
    @router.get("/.well-known/oauth-protected-resource/mcp")
    async def protected_resource_metadata() -> JSONResponse:
        _ensure_gateway_enabled()
        base = _require_https_public_base_url()
        model = ProtectedResourceMetadata(
            resource=f"{base}/mcp",  # type: ignore[arg-type]
            authorization_servers=[base],  # type: ignore[list-item]
            scopes_supported=list(MCP_SUPPORTED_SCOPES),
            bearer_methods_supported=["header"],
        )
        payload = model.model_dump(mode="json", exclude_none=True)
        payload["resource"] = f"{base}/mcp"
        payload["authorization_servers"] = [base]
        return JSONResponse(content=payload)

    # 2. RFC 8414 Authorization Server Metadata
    @router.get("/.well-known/oauth-authorization-server")
    async def authorization_server_metadata() -> JSONResponse:
        _ensure_gateway_enabled()
        base = _require_https_public_base_url()
        model = OAuthMetadata(
            issuer=base,  # type: ignore[arg-type]
            authorization_endpoint=f"{base}/api/v1/oauth/mcp/authorize",  # type: ignore[arg-type]
            token_endpoint=f"{base}/api/v1/oauth/mcp/token",  # type: ignore[arg-type]
            registration_endpoint=f"{base}/api/v1/oauth/mcp/register",  # type: ignore[arg-type]
            revocation_endpoint=f"{base}/api/v1/oauth/mcp/revoke",  # type: ignore[arg-type]
            scopes_supported=list(MCP_SUPPORTED_SCOPES),
            response_types_supported=["code"],
            grant_types_supported=["authorization_code", "refresh_token"],
            token_endpoint_auth_methods_supported=["none", "client_secret_post"],
            revocation_endpoint_auth_methods_supported=["none", "client_secret_post"],
            code_challenge_methods_supported=["S256"],
            client_id_metadata_document_supported=True,
            authorization_response_iss_parameter_supported=True,
        )
        payload = model.model_dump(mode="json", exclude_none=True)
        payload["issuer"] = base
        payload["jwks_uri"] = f"{base}/api/v1/oauth/mcp/jwks.json"
        return JSONResponse(content=payload)

    # 3. JWKS Public Key Set
    @router.get("/api/v1/oauth/mcp/jwks.json")
    async def jwks_endpoint() -> JSONResponse:
        _ensure_gateway_enabled()
        return JSONResponse(
            content=get_public_jwks(),
            headers={"Cache-Control": "public, max-age=300"},
        )

    # 4. RFC 7591 Dynamic Client Registration (DCR)
    @router.post("/api/v1/oauth/mcp/register")
    async def register_client(request: Request) -> JSONResponse:
        _ensure_gateway_enabled()
        _require_https_public_base_url()

        # Pre-parse body size cap before touching Redis/JSON parser.
        try:
            body = await _read_bounded_json_body(request, max_bytes=DCR_MAX_BODY_BYTES)
        except HTTPException as exc:
            if exc.status_code == 413:
                return _oauth_error_response(
                    "invalid_client_metadata",
                    "Registration payload exceeds maximum allowed size",
                    status_code=413,
                )
            return _oauth_error_response("invalid_client_metadata", str(exc.detail))

        await _enforce_dcr_ip_rate_limit(request)

        raw_client_name = body.get("client_name")
        if raw_client_name is not None and (
            not isinstance(raw_client_name, str)
            or len(raw_client_name) > DCR_MAX_CLIENT_NAME_CHARS
        ):
            return _oauth_error_response(
                "invalid_client_metadata",
                "client_name exceeds maximum length",
            )
        raw_scope = body.get("scope")
        if raw_scope is not None and (
            not isinstance(raw_scope, str) or len(raw_scope) > DCR_MAX_SCOPE_CHARS
        ):
            return _oauth_error_response(
                "invalid_client_metadata",
                "scope exceeds maximum length",
            )
        raw_redirects = body.get("redirect_uris")
        if (
            not isinstance(raw_redirects, list)
            or not (1 <= len(raw_redirects) <= DCR_MAX_REDIRECT_URIS)
            or not all(isinstance(u, str) for u in raw_redirects)
        ):
            return _oauth_error_response(
                "invalid_redirect_uri",
                "redirect_uris must contain between 1 and 10 string entries",
            )

        try:
            meta = OAuthClientMetadata.model_validate(body)
        except Exception:
            return _oauth_error_response(
                "invalid_client_metadata",
                "Client metadata validation failed",
            )

        auth_method = meta.token_endpoint_auth_method or "none"
        if auth_method not in ("none", "client_secret_post"):
            return _oauth_error_response(
                "invalid_client_metadata",
                "token_endpoint_auth_method must be 'none' or 'client_secret_post'",
            )

        # Preserve exact validated raw strings (never Pydantic AnyUrl-normalized copies).
        redirect_uris = list(raw_redirects)
        optional_allowlist = get_mcp_allowed_redirect_uris()
        for uri in redirect_uris:
            try:
                info = validate_redirect_uri_syntax(uri)
            except ValueError as exc:
                return _oauth_error_response("invalid_redirect_uri", str(exc))
            if info["is_loopback"] and auth_method != "none":
                return _oauth_error_response(
                    "invalid_redirect_uri",
                    "Loopback redirect_uri is only allowed for public native clients",
                )
            if optional_allowlist is not None and not redirect_uri_matches_registered(
                uri,
                optional_allowlist,
                allow_loopback_dynamic_port=(auth_method == "none"),
            ):
                return _oauth_error_response(
                    "invalid_redirect_uri",
                    "redirect_uri is not permitted by deployment policy",
                )

        grant_types = list(meta.grant_types or ["authorization_code", "refresh_token"])
        if not set(grant_types).issubset({"authorization_code", "refresh_token"}):
            return _oauth_error_response(
                "invalid_client_metadata",
                "Unsupported grant_types",
            )
        response_types = list(meta.response_types or ["code"])
        if response_types != ["code"]:
            return _oauth_error_response(
                "invalid_client_metadata",
                "Only response_types=['code'] is supported",
            )

        # Deduct global registration budget only AFTER metadata validation succeeds.
        await _enforce_dcr_global_budget()

        client_id = f"dl_cli_{secrets.token_hex(16)}"
        client_name = (meta.client_name or "MCP Client").strip()[:DCR_MAX_CLIENT_NAME_CHARS] or "MCP Client"
        client_secret: str | None = None
        client_secret_hash: str | None = None
        if auth_method == "client_secret_post":
            client_secret = f"dl_cs_{secrets.token_urlsafe(32)}"
            client_secret_hash = _sha256_hex(client_secret)

        extra_meta = {
            "client_uri": str(meta.client_uri) if meta.client_uri else None,
            "logo_uri": str(meta.logo_uri) if meta.logo_uri else None,
        }
        await _db_insert_client(
            client_id=client_id,
            client_name=client_name,
            client_secret_hash=client_secret_hash,
            token_endpoint_auth_method=auth_method,
            redirect_uris=redirect_uris,
            grant_types=grant_types,
            response_types=response_types,
            scope=meta.scope,
            metadata=extra_meta,
        )

        resp_payload: dict[str, Any] = {
            "client_id": client_id,
            "client_id_issued_at": int(time.time()),
            "client_name": client_name,
            "redirect_uris": redirect_uris,
            "grant_types": grant_types,
            "response_types": response_types,
            "token_endpoint_auth_method": auth_method,
        }
        if client_secret is not None:
            resp_payload["client_secret"] = client_secret
            resp_payload["client_secret_expires_at"] = 0
        return JSONResponse(status_code=201, content=resp_payload, headers=_NO_STORE_HEADERS)

    # 5. OAuth 2.1 Authorization Endpoint (cheap checks BEFORE network/DB -> 302 to consent)
    @router.get("/api/v1/oauth/mcp/authorize")
    async def authorize(
        request: Request,
        response_type: str = Query(default=""),
        client_id: str = Query(default=""),
        redirect_uri: str = Query(default=""),
        scope: str | None = Query(default=None),
        state: str | None = Query(default=None),
        code_challenge: str = Query(default=""),
        code_challenge_method: str = Query(default=""),
        resource: str | None = Query(default=None),
    ) -> Response:
        _ensure_gateway_enabled()
        base = _require_https_public_base_url()
        expected_resource = f"{base}/mcp"

        # Step 0: Cheap, zero-I/O input validation BEFORE any CIMD network fetch or DB query.
        cid = (client_id or "").strip()
        if not cid:
            return _oauth_error_response("invalid_client", "Missing client_id")
        if cid.startswith(("https://", "http://")):
            try:
                validate_cimd_url_syntax(cid)
            except ValueError as exc:
                return _oauth_error_response("invalid_client", str(exc))

        try:
            redirect_info = validate_redirect_uri_syntax(redirect_uri)
        except ValueError as exc:
            return _oauth_error_response("invalid_redirect_uri", str(exc))

        if response_type != "code":
            return _oauth_error_response(
                "unsupported_response_type",
                "Only response_type=code is supported",
            )
        if code_challenge_method != "S256":
            return _oauth_error_response(
                "invalid_request",
                "PKCE code_challenge_method must be S256",
            )
        if not code_challenge or not _PKCE_CHALLENGE_RE.match(code_challenge):
            return _oauth_error_response("invalid_request", "Invalid PKCE code_challenge")
        if resource is not None and resource.strip() != expected_resource:
            return _oauth_error_response(
                "invalid_target",
                "resource must match the MCP endpoint URL",
            )
        if scope is not None and scope.strip():
            requested_scopes = list(dict.fromkeys(scope.strip().split()))
            invalid = [s for s in requested_scopes if s not in _SUPPORTED_SCOPE_SET]
            if invalid:
                return _oauth_error_response(
                    "invalid_scope",
                    f"Unsupported scope(s): {', '.join(invalid)}",
                )
        else:
            requested_scopes = list(MCP_RESOURCE_SCOPES)

        # Step 1: Resolve client (CIMD network fetch or DCR DB lookup) & match redirect_uri.
        caller_ip = extract_client_ip(request)
        try:
            client = await _resolve_client(cid, caller_ip=caller_ip)
        except CimdRateLimitError as exc:
            return _oauth_error_response(
                "temporarily_unavailable",
                str(exc),
                status_code=exc.status_code,
            )
        except ValueError as exc:
            return _oauth_error_response("invalid_client", str(exc))

        allow_loopback_port = client.get("token_endpoint_auth_method") == "none"
        if not redirect_uri_matches_registered(
            redirect_uri,
            client["redirect_uris"],
            allow_loopback_dynamic_port=allow_loopback_port,
        ):
            return _oauth_error_response(
                "invalid_redirect_uri",
                "redirect_uri does not match registered client",
            )

        optional_allowlist = get_mcp_allowed_redirect_uris()
        if optional_allowlist is not None and not redirect_uri_matches_registered(
            redirect_uri,
            optional_allowlist,
            allow_loopback_dynamic_port=allow_loopback_port,
        ):
            return _oauth_error_response(
                "invalid_redirect_uri",
                "redirect_uri is not permitted by deployment policy",
            )

        req_id = secrets.token_urlsafe(32)
        auth_req = {
            "client_id": client["client_id"],
            "client_name": client["client_name"],
            "client_uri": client.get("client_uri"),
            "logo_uri": client.get("logo_uri"),
            "registration_source": client.get("registration_source", "dcr"),
            "redirect_uri": redirect_uri,
            "redirect_uri_origin": redirect_info["origin_display"],
            "scopes": requested_scopes,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "resource": expected_resource,
            "created_at": int(time.time()),
        }
        await _redis_set_json(_authreq_cache_key(req_id), auth_req, AUTH_REQUEST_TTL_SECONDS)

        consent_url = f"/oauth/mcp/consent?{urlencode({'req_id': req_id})}"
        return RedirectResponse(url=consent_url, status_code=302, headers=_NO_STORE_HEADERS)

    # 6. Consent Details (GET)
    @router.get("/api/v1/oauth/mcp/consent/{req_id}")
    async def get_consent_details(
        req_id: str,
        request: Request,
        user_id: CurrentUserId,
    ) -> JSONResponse:
        _ensure_gateway_enabled()
        _require_interactive_user_session(request, user_id)

        try:
            member_ok, _ = await _check_member_active(user_id)
        except GrantCheckUnavailableError as exc:
            raise HTTPException(status_code=503, detail="Member status unavailable") from exc
        if not member_ok:
            raise HTTPException(status_code=403, detail="Account is not an active team member")

        auth_req = await _redis_get_json(_authreq_cache_key(req_id))
        if auth_req is None:
            raise HTTPException(status_code=404, detail="授权请求不存在或已过期，请从客户端重新发起连接。")

        email: str | None = None
        try:
            from src.server.database.user import get_user

            user_row = await get_user(user_id)
            if isinstance(user_row, dict) and user_row.get("email"):
                email = str(user_row["email"])
        except Exception:
            email = None

        tier = await get_user_tier(user_id)
        scopes_payload = [
            {
                "scope": s,
                "label": SCOPE_DESCRIPTIONS.get(s, {}).get("label", s),
                "description": SCOPE_DESCRIPTIONS.get(s, {}).get("description", ""),
            }
            for s in auth_req.get("scopes", [])
        ]

        redirect_uri_origin = auth_req.get("redirect_uri_origin")
        if not redirect_uri_origin and auth_req.get("redirect_uri"):
            try:
                redirect_uri_origin = validate_redirect_uri_syntax(str(auth_req["redirect_uri"]))[
                    "origin_display"
                ]
            except ValueError:
                redirect_uri_origin = ""

        reg_source = str(auth_req.get("registration_source") or "dcr")

        return JSONResponse(
            content={
                "req_id": req_id,
                "client_id": auth_req["client_id"],
                "client_name": auth_req["client_name"],
                "client_name_self_asserted": reg_source != "cimd",
                "client_uri": auth_req.get("client_uri"),
                "logo_uri": auth_req.get("logo_uri"),
                "registration_source": reg_source,
                "redirect_uri_origin": redirect_uri_origin,
                "resource": auth_req["resource"],
                "scopes": scopes_payload,
                "user": {
                    "user_id": user_id,
                    "email": email,
                    "tier": tier,
                },
            },
            headers=_CONSENT_SECURITY_HEADERS,
        )

    # 7. Consent Approve / Deny (POST)
    @router.post("/api/v1/oauth/mcp/consent/{req_id}")
    async def submit_consent_decision(
        req_id: str,
        body: ConsentDecisionRequest,
        request: Request,
        user_id: CurrentUserId,
    ) -> JSONResponse:
        _ensure_gateway_enabled()
        _require_interactive_user_session(request, user_id)
        base = _require_https_public_base_url()

        try:
            member_ok, _ = await _check_member_active(user_id)
        except GrantCheckUnavailableError as exc:
            raise HTTPException(status_code=503, detail="Member status unavailable") from exc
        if not member_ok:
            raise HTTPException(status_code=403, detail="Account is not an active team member")

        # Validate approved_scopes against pending request before consuming if invalid.
        peek = await _redis_get_json(_authreq_cache_key(req_id))
        if peek is None:
            raise HTTPException(status_code=404, detail="授权请求不存在或已过期，请从客户端重新发起连接。")

        requested_scopes = list(peek.get("scopes") or [])
        if body.decision == "approve":
            if body.approved_scopes is not None:
                approved_scopes = [
                    s for s in dict.fromkeys(body.approved_scopes) if s in requested_scopes
                ]
            else:
                approved_scopes = requested_scopes
            if not any(s in _RESOURCE_SCOPE_SET for s in approved_scopes):
                raise HTTPException(status_code=400, detail="请至少授予一项访问权限。")
        else:
            approved_scopes = []

        # Single-use atomic consume of auth request.
        auth_req = await _redis_getdel_json(_authreq_cache_key(req_id))
        if auth_req is None:
            raise HTTPException(status_code=404, detail="授权请求不存在或已过期，请从客户端重新发起连接。")

        redirect_uri = str(auth_req["redirect_uri"])
        state = auth_req.get("state")

        if body.decision == "deny":
            return JSONResponse(
                content={
                    "redirect_url": _build_redirect_url(
                        redirect_uri,
                        error="access_denied",
                        error_description="User denied the authorization request",
                        state=state,
                        iss=base,
                    )
                },
                headers=_CONSENT_SECURITY_HEADERS,
            )

        grant_id, scopes_changed, grant_version = await _db_upsert_active_grant(
            user_id=user_id,
            client_id=str(auth_req["client_id"]),
            client_name=str(auth_req["client_name"]),
            scopes=approved_scopes,
            resource=str(auth_req["resource"]),
        )
        if scopes_changed:
            try:
                await _purge_grant_positive_cache_strict(grant_id, min_version=grant_version)
            except GrantCachePurgeError as exc:
                raise HTTPException(
                    status_code=503,
                    detail="权限范围已更新但缓存清理失败，请重试。",
                ) from exc

        code = f"dl_ac_{secrets.token_urlsafe(32)}"
        authorization_id = str(uuid4())
        code_record = {
            "user_id": user_id,
            "grant_id": grant_id,
            "grant_version": grant_version,
            "authorization_id": authorization_id,
            "client_id": str(auth_req["client_id"]),
            "redirect_uri": redirect_uri,
            "code_challenge": str(auth_req["code_challenge"]),
            "code_challenge_method": "S256",
            "scopes": approved_scopes,
            "resource": str(auth_req["resource"]),
            "issued_at": int(time.time()),
        }
        await _redis_set_json(_code_cache_key(code), code_record, AUTH_CODE_TTL_SECONDS)

        return JSONResponse(
            content={
                "redirect_url": _build_redirect_url(
                    redirect_uri,
                    code=code,
                    state=state,
                    iss=base,
                )
            },
            headers=_CONSENT_SECURITY_HEADERS,
        )

    # 8. Token Endpoint (authorization_code + rotating refresh_token)
    @router.post("/api/v1/oauth/mcp/token")
    async def token_endpoint(request: Request) -> JSONResponse:
        _ensure_gateway_enabled()
        base = _require_https_public_base_url()
        expected_resource = f"{base}/mcp"

        try:
            params = await _read_bounded_oauth_params(request, max_bytes=TOKEN_MAX_BODY_BYTES)
        except HTTPException as exc:
            if exc.status_code == 413:
                return _oauth_error_response(
                    "invalid_request",
                    "Token request body exceeds maximum allowed size",
                    status_code=413,
                )
            return _oauth_error_response("invalid_request", str(exc.detail))

        basic_cid, basic_secret = _extract_basic_auth(request)
        grant_type = params.get("grant_type", "").strip()
        client_id = (params.get("client_id") or basic_cid or "").strip()
        client_secret = params.get("client_secret") or basic_secret or ""
        resource_param = params.get("resource", "").strip()

        if not client_id:
            return _oauth_error_response("invalid_request", "Missing client_id")

        if resource_param and resource_param != expected_resource:
            return _oauth_error_response(
                "invalid_target",
                "resource must match the MCP endpoint URL",
            )

        # Authenticate DCR client credentials before touching codes/refresh tokens.
        if not client_id.startswith(("https://", "http://")):
            try:
                await _authenticate_client_for_token_or_revoke(
                    client_id=client_id,
                    client_secret=client_secret,
                    caller_ip=extract_client_ip(request),
                )
            except HTTPException as exc:
                return _oauth_error_response(
                    "invalid_client",
                    str(exc.detail),
                    status_code=exc.status_code,
                )

        if grant_type == "authorization_code":
            code = params.get("code", "").strip()
            redirect_uri = params.get("redirect_uri", "")
            code_verifier = params.get("code_verifier", "").strip()

            if not code or not redirect_uri or not code_verifier:
                return _oauth_error_response(
                    "invalid_request",
                    "code, redirect_uri, and code_verifier are required",
                )

            async def _replay_response(marker: dict[str, Any] | None) -> JSONResponse:
                # RFC 6749 §4.1.2: revoke only after the replay binding verifies.
                if isinstance(marker, dict) and _replay_marker_matches_request(
                    marker,
                    client_id=client_id,
                    redirect_uri=redirect_uri,
                    code_verifier=code_verifier,
                ):
                    replayed_grant_id = marker.get("grant_id")
                    if isinstance(replayed_grant_id, str) and replayed_grant_id:
                        replayed_authz_id = marker.get("authorization_id")
                        try:
                            if isinstance(replayed_authz_id, str) and replayed_authz_id:
                                await revoke_mcp_authorization(
                                    replayed_grant_id, replayed_authz_id
                                )
                            else:
                                await revoke_mcp_grant(
                                    replayed_grant_id, reason="auth_code_reuse"
                                )
                        except Exception:
                            logger.warning(
                                "Failed to revoke on auth code replay grant_id=%s",
                                replayed_grant_id,
                            )
                return _oauth_error_response(
                    "invalid_grant",
                    "Authorization code has already been redeemed",
                )

            used_marker = await _redis_get_json(_code_used_cache_key(code))
            if used_marker is not None:
                return await _replay_response(used_marker)

            # Peek code record and verify client_id, redirect_uri, PKCE BEFORE consuming!
            code_record = await _redis_get_json(_code_cache_key(code))
            if code_record is None:
                # A concurrent redemption may have consumed the code between the two reads:
                # its replay marker is set by then, so take the same replay path.
                used_marker = await _redis_get_json(_code_used_cache_key(code))
                if used_marker is not None:
                    return await _replay_response(used_marker)
                return _oauth_error_response(
                    "invalid_grant",
                    "Authorization code is invalid or expired",
                )

            if not hmac.compare_digest(str(code_record["client_id"]), client_id):
                return _oauth_error_response("invalid_grant", "client_id mismatch")
            # Redirect URIs are public values: plain equality on the stored original text.
            if str(code_record["redirect_uri"]) != redirect_uri:
                return _oauth_error_response("invalid_grant", "redirect_uri mismatch")
            if code_record.get("code_challenge_method") != "S256":
                return _oauth_error_response("invalid_grant", "Unsupported PKCE method")
            if not _verify_pkce_s256(code_verifier, str(code_record["code_challenge"])):
                return _oauth_error_response("invalid_grant", "PKCE verification failed")

            grant_id = str(code_record["grant_id"])
            expected_grant_version = int(code_record.get("grant_version") or 1)
            user_id = str(code_record["user_id"])
            scopes = list(code_record.get("scopes") or [])
            token_resource = str(code_record.get("resource") or expected_resource)

            if token_resource != expected_resource:
                return _oauth_error_response("invalid_target", "Resource mismatch")

            # Verify grant is active, its version matches the code's grant_version, and scopes still hold.
            grant = await _db_get_grant(grant_id)
            if grant is None or grant.get("revoked_at") is not None:
                return _oauth_error_response("invalid_grant", "Grant is no longer active")
            current_version = int(grant.get("version") or 1)
            current_scopes = list(grant.get("scopes") or [])
            if current_version != expected_grant_version or not set(scopes).issubset(
                set(current_scopes)
            ):
                return _oauth_error_response(
                    "invalid_grant",
                    "Grant permissions changed after authorization code was issued",
                )

            try:
                member_ok, _ = await _check_member_active(user_id)
            except GrantCheckUnavailableError as exc:
                raise HTTPException(status_code=503, detail="Member status unavailable") from exc
            if not member_ok:
                return _oauth_error_response("invalid_grant", "Account is no longer active")

            raw_aid = code_record.get("authorization_id")
            authorization_id = raw_aid if isinstance(raw_aid, str) and raw_aid else None

            # Mint access token before DB write / code consume so signing errors do not eat the code.
            access_token = mint_access_token(
                user_id=user_id,
                client_id=client_id,
                grant_id=grant_id,
                scopes=scopes,
                resource=expected_resource,
                issuer=base,
                authorization_id=authorization_id,
            )

            async def _grant_changed_response() -> JSONResponse:
                # A concurrent exchange may already have consumed this code: treat it as a replay.
                used_marker = await _redis_get_json(_code_used_cache_key(code))
                if used_marker is not None:
                    return await _replay_response(used_marker)
                return _oauth_error_response(
                    "invalid_grant",
                    "Grant permissions changed before token issuance",
                )

            # Persist refresh token (or touch grant) BEFORE consuming the code and writing the
            # replay marker so any replay seeing the marker is guaranteed to find and revoke it.
            raw_rt: str | None = None
            if "offline_access" in scopes:
                try:
                    _, raw_rt = await _db_create_refresh_token(
                        grant_id=grant_id,
                        user_id=user_id,
                        client_id=client_id,
                        scopes=scopes,
                        resource=expected_resource,
                        expected_grant_version=expected_grant_version,
                        authorization_id=authorization_id,
                    )
                except GrantVersionMismatchError:
                    return await _grant_changed_response()
            else:
                touched = await _db_touch_grant_last_used(
                    grant_id,
                    expected_version=expected_grant_version,
                )
                if not touched:
                    return await _grant_changed_response()

            # Atomically consume authorization code AND set bound replay marker (tri-state, no non-atomic fallback).
            marker_payload: dict[str, Any] = {
                "grant_id": grant_id,
                "client_id": str(code_record["client_id"]),
                "redirect_uri": str(code_record["redirect_uri"]),
                "code_challenge": str(code_record["code_challenge"]),
                "code_challenge_method": "S256",
                "used_at": int(time.time()),
            }
            if authorization_id is not None:
                marker_payload["authorization_id"] = authorization_id
            try:
                consume_status, consume_payload = await _redis_consume_code_and_mark_used(
                    _code_cache_key(code),
                    _code_used_cache_key(code),
                    marker_payload=marker_payload,
                )
            except AuthCodeStoreUnavailableError:
                return _oauth_error_response(
                    "temporarily_unavailable",
                    "Authorization code store unavailable; please retry",
                    status_code=503,
                    extra_headers={"Retry-After": "5"},
                )

            if consume_status == "already_used":
                return await _replay_response(consume_payload)
            if consume_status != "consumed":
                # Code expired between peek and consume -> reject cleanly WITHOUT revoking grant.
                # Any refresh token created above was never returned to any caller and expires naturally.
                return _oauth_error_response(
                    "invalid_grant",
                    "Authorization code is invalid or expired",
                )

            response_body: dict[str, Any] = {
                "access_token": access_token,
                "token_type": "Bearer",
                "expires_in": ACCESS_TOKEN_TTL_SECONDS,
                "scope": " ".join(scopes),
            }
            if raw_rt is not None:
                response_body["refresh_token"] = raw_rt

            return JSONResponse(content=response_body, headers=_NO_STORE_HEADERS)

        if grant_type == "refresh_token":
            refresh_token = params.get("refresh_token", "").strip()
            if not refresh_token:
                return _oauth_error_response("invalid_request", "Missing refresh_token")

            async def _pre_commit_refresh(
                uid: str,
                gid: str,
                rt_scopes: list[str],
                rt_resource: str,
                txn_conn: Any,
                aid: str | None,
            ) -> str:
                member_ok, _ = await _check_member_active(uid, conn=txn_conn)
                if not member_ok:
                    raise PermissionError("member_removed")
                return mint_access_token(
                    user_id=uid,
                    client_id=client_id,
                    grant_id=gid,
                    scopes=rt_scopes,
                    resource=rt_resource,
                    issuer=base,
                    authorization_id=aid,
                )

            try:
                status, info = await _db_rotate_refresh_token(
                    raw_token=refresh_token,
                    client_id=client_id,
                    expected_resource=expected_resource,
                    pre_commit_check=_pre_commit_refresh,
                )
            except GrantCheckUnavailableError:
                return _oauth_error_response(
                    "temporarily_unavailable",
                    "Member status service unavailable; please retry",
                    status_code=503,
                    extra_headers={"Retry-After": "5"},
                )
            except Exception as exc:
                logger.error("Refresh token minting/rotation failed: %s", type(exc).__name__)
                return _oauth_error_response(
                    "temporarily_unavailable",
                    "Unable to issue refreshed access token; please retry",
                    status_code=503,
                    extra_headers={"Retry-After": "5"},
                )

            if status == "reused":
                return _oauth_error_response(
                    "invalid_grant",
                    "Refresh token reuse detected; grant has been revoked",
                )
            if status != "ok":
                return _oauth_error_response(
                    "invalid_grant",
                    "Refresh token is invalid, expired, or revoked",
                )

            return JSONResponse(
                content={
                    "access_token": str(info["access_token"]),
                    "token_type": "Bearer",
                    "expires_in": ACCESS_TOKEN_TTL_SECONDS,
                    "scope": " ".join(info["scopes"]),
                    "refresh_token": str(info["new_refresh_token"]),
                },
                headers=_NO_STORE_HEADERS,
            )

        return _oauth_error_response("unsupported_grant_type", "Unsupported grant_type")

    # 9. RFC 7009 Token Revocation Endpoint (bounded body, required fields before CIMD, client auth + ownership check + fail-loud storage errors)
    @router.post("/api/v1/oauth/mcp/revoke")
    async def revoke_endpoint(request: Request) -> Response:
        _ensure_gateway_enabled()
        try:
            params = await _read_bounded_oauth_params(request, max_bytes=TOKEN_MAX_BODY_BYTES)
        except HTTPException as exc:
            if exc.status_code == 413:
                return _oauth_error_response(
                    "invalid_request",
                    "Revocation request body exceeds maximum allowed size",
                    status_code=413,
                )
            return _oauth_error_response("invalid_request", str(exc.detail))

        basic_cid, basic_secret = _extract_basic_auth(request)
        client_id = (params.get("client_id") or basic_cid or "").strip()
        client_secret = params.get("client_secret") or basic_secret or ""
        token = params.get("token", "").strip()

        # Validate required fields BEFORE initiating any CIMD network fetch.
        if not client_id:
            return _oauth_error_response("invalid_request", "Missing client_id")
        if not token:
            return _oauth_error_response("invalid_request", "Missing token")

        try:
            await _authenticate_client_for_token_or_revoke(
                client_id=client_id,
                client_secret=client_secret,
                caller_ip=extract_client_ip(request),
            )
        except HTTPException as exc:
            return _oauth_error_response(
                "invalid_client",
                str(exc.detail),
                status_code=exc.status_code,
            )
        except Exception as exc:
            logger.error("Revocation client lookup storage error: %s", type(exc).__name__)
            return _oauth_error_response(
                "temporarily_unavailable",
                "Revocation storage unavailable; please retry",
                status_code=503,
                extra_headers={"Retry-After": "5"},
            )

        target_grant_id: str | None = None
        token_owner_client_id: str | None = None

        if token.startswith("dl_rt_"):
            try:
                owner = await _db_find_refresh_token_owner(token)
            except Exception as exc:
                logger.error("Revocation refresh-token DB lookup failed: %s", type(exc).__name__)
                return _oauth_error_response(
                    "temporarily_unavailable",
                    "Revocation storage unavailable; please retry",
                    status_code=503,
                    extra_headers={"Retry-After": "5"},
                )
            if owner is not None:
                target_grant_id, token_owner_client_id = owner
        else:
            try:
                header = jwt.get_unverified_header(token)
                kid = header.get("kid")
                local_keys = get_local_verification_keys()
                signing_key = local_keys.get(kid) if isinstance(kid, str) else None
                if signing_key is not None:
                    claims = jwt.decode(
                        token,
                        signing_key,
                        algorithms=["RS256"],
                        options={"verify_aud": False, "verify_exp": False},
                    )
                    sid = claims.get("sid")
                    cid_claim = claims.get("client_id")
                    if isinstance(sid, str) and sid:
                        target_grant_id = sid
                        token_owner_client_id = (
                            cid_claim if isinstance(cid_claim, str) and cid_claim else None
                        )
            except jwt.InvalidTokenError:
                target_grant_id = None

        if target_grant_id is not None:
            if token_owner_client_id is None:
                try:
                    grant_row = await _db_get_grant(target_grant_id)
                except Exception as exc:
                    logger.error("Revocation grant lookup failed: %s", type(exc).__name__)
                    return _oauth_error_response(
                        "temporarily_unavailable",
                        "Revocation storage unavailable; please retry",
                        status_code=503,
                        extra_headers={"Retry-After": "5"},
                    )
                token_owner_client_id = (
                    str(grant_row["client_id"]) if grant_row is not None else None
                )

            if token_owner_client_id is not None and not hmac.compare_digest(
                token_owner_client_id, client_id
            ):
                return _oauth_error_response(
                    "invalid_client",
                    "Token does not belong to the authenticated client",
                    status_code=403,
                )

            try:
                await revoke_mcp_grant(target_grant_id, reason="client_revoked")
            except (GrantCachePurgeError, Exception) as exc:
                logger.error("Revocation persistence/cache purge failed: %s", type(exc).__name__)
                return _oauth_error_response(
                    "temporarily_unavailable",
                    "Revocation storage unavailable; please retry",
                    status_code=503,
                    extra_headers={"Retry-After": "5"},
                )

        return JSONResponse(content={"revoked": True}, headers=_NO_STORE_HEADERS)

    # 10. Settings Page Grant Management APIs
    @router.get("/api/v1/dalton/integrations/mcp-grants")
    async def list_mcp_grants(
        request: Request,
        user_id: CurrentUserId,
    ) -> JSONResponse:
        _ensure_gateway_enabled()
        _require_interactive_user_session(request, user_id)
        rows = await _db_list_active_grants_for_user(user_id)
        grants = [
            {
                "grant_id": str(r["id"]),
                "client_id": str(r["client_id"]),
                "client_name": str(r["client_name"]),
                "scopes": list(r.get("scopes") or []),
                "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
                "last_used_at": r["last_used_at"].isoformat() if r.get("last_used_at") else None,
            }
            for r in rows
        ]
        return JSONResponse(content={"grants": grants}, headers=_NO_STORE_HEADERS)

    @router.delete("/api/v1/dalton/integrations/mcp-grants/{grant_id}")
    async def delete_mcp_grant(
        grant_id: str,
        request: Request,
        user_id: CurrentUserId,
    ) -> JSONResponse:
        _ensure_gateway_enabled()
        _require_interactive_user_session(request, user_id)
        try:
            revoked = await revoke_mcp_grant(
                grant_id,
                reason="user_revoked",
                expected_user_id=user_id,
            )
        except GrantCachePurgeError as exc:
            raise HTTPException(
                status_code=503,
                detail="授权已从数据库撤销，但缓存清理失败，请重试以确认即时生效。",
                headers={"Retry-After": "5"},
            ) from exc
        if not revoked:
            raise HTTPException(status_code=404, detail="未找到该授权记录")
        return JSONResponse(
            content={"revoked": True, "grant_id": grant_id},
            headers=_NO_STORE_HEADERS,
        )

    return router


__all__ = [
    "ACCESS_TOKEN_TTL_SECONDS",
    "AUTH_CODE_TTL_SECONDS",
    "AUTH_CODE_USED_MARKER_TTL_SECONDS",
    "AUTH_REQUEST_TTL_SECONDS",
    "AUTHZ_REVOKED_TTL_SECONDS",
    "CIMD_FETCH_TIMEOUT_SECONDS",
    "CIMD_MAX_CONCURRENCY",
    "CIMD_MAX_RESPONSE_BYTES",
    "CIMD_RATE_LIMIT_PER_MINUTE",
    "CimdRateLimitError",
    "DCR_GLOBAL_RATE_LIMIT_PER_HOUR",
    "DCR_MAX_BODY_BYTES",
    "DCR_MAX_REDIRECT_URIS",
    "DCR_RATE_LIMIT_PER_HOUR",
    "GRANT_LIVENESS_CACHE_TTL_SECONDS",
    "GRANT_REVOKED_TOMBSTONE_TTL_SECONDS",
    "GrantCachePurgeError",
    "GrantCheckUnavailableError",
    "MCP_RESOURCE_SCOPES",
    "MCP_SUPPORTED_SCOPES",
    "REFRESH_TOKEN_TTL_DAYS",
    "SCOPE_DESCRIPTIONS",
    "build_oauth_router",
    "compute_pkce_s256_challenge",
    "fetch_cimd_metadata",
    "get_local_verification_keys",
    "get_mcp_allowed_redirect_uris",
    "get_mcp_public_base_url",
    "get_mcp_resource_url",
    "get_public_jwks",
    "has_local_signing_key",
    "load_signing_key",
    "mint_access_token",
    "redirect_uri_matches_registered",
    "revoke_mcp_authorization",
    "revoke_mcp_grant",
    "validate_cimd_url_syntax",
    "validate_mcp_public_base_url",
    "validate_redirect_uri_syntax",
    "verify_mcp_access_token",
    "verify_mcp_grant_active",
]
