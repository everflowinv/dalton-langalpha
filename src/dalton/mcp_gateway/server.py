"""Stateless Streamable HTTP `/mcp` host and service-level instructions for Dalton MCP gateway.

Core-universal module (zero deployment-proprietary or single-vendor identifiers).
Mounted only when ``CapabilityId.MCP_GATEWAY`` is enabled.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from mcp.server.mcpserver import MCPServer
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.config.settings import get_allowed_origins
from src.dalton.access_tiers import get_user_tier
from src.dalton.auth.sessions import extract_client_ip
from src.dalton.capabilities import CapabilityId, has_capability
from src.dalton.company_identity import is_company_system_user
from src.dalton.mcp_gateway.oauth import (
    MCP_RESOURCE_SCOPES,
    build_oauth_router,
    get_mcp_public_base_url,
    get_mcp_resource_url,
    validate_mcp_public_base_url,
    verify_mcp_access_token,
)
from src.dalton.mcp_gateway.pats import (
    build_pat_router,
    is_mcp_pat,
    verify_mcp_pat,
)
from src.server.database.shared_workspaces import is_holder
from src.server.dependencies.principal import Principal
from src.server.utils.api import admit_caller

logger = logging.getLogger(__name__)

# Service-level InitializeResult.instructions (strictly <= 512 chars per §1.3).
MCP_SERVER_INSTRUCTIONS: str = (
    "Dalton 投研网关。调用守则：\n"
    "1. 数据、工作区、报告查询直接返回；长文被截断时传 offset_chars 分段续读。\n"
    "2. submit_research_task、run_company_model、run_automation 为异步提交，立即返回 task_id，后台耗时 2–20 分钟。\n"
    "3. 严禁因超时或等待重复调用提交工具（重试必须传同一 idempotency_key）；严禁在同一轮回复内循环轮询 get_task_status——拿到 task_id 后直接告知用户任务已启动并附 dalton_url，等用户追问时再调 get_task_status / get_task_result。\n"
    "4. Deep Research 引用优先用 search / fetch；结构化行情、财报、预期、研究库与建模优先用专用工具。"
)
assert len(MCP_SERVER_INSTRUCTIONS) <= 512, (
    f"MCP_SERVER_INSTRUCTIONS length {len(MCP_SERVER_INSTRUCTIONS)} exceeds 512-char limit"
)

# Per-request authenticated principal & grant_id passed into MCP tool handlers.
_current_principal: contextvars.ContextVar[Principal | None] = contextvars.ContextVar(
    "dalton_mcp_current_principal",
    default=None,
)
_current_grant_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "dalton_mcp_current_grant_id",
    default=None,
)
_current_caller_ip: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "dalton_mcp_current_caller_ip",
    default=None,
)

# Shared server and lifespan-managed session manager (populated when mounted).
_mcp_server_singleton: MCPServer | None = None
_active_session_manager: StreamableHTTPSessionManager | None = None

_STATELESS_TRANSPORT_SECURITY = TransportSecuritySettings(
    enable_dns_rebinding_protection=False,
)


def current_mcp_principal() -> Principal | None:
    """Return the authenticated ``Principal`` for the current `/mcp` tool call."""
    return _current_principal.get()


def current_mcp_grant_id() -> str | None:
    """Return the OAuth grant UUID (`sid`) for the current `/mcp` tool call."""
    return _current_grant_id.get()


def current_mcp_caller_ip() -> str | None:
    """Return the resolved caller IP for the current `/mcp` request."""
    return _current_caller_ip.get()


def require_mcp_principal(*required_scopes: str) -> Principal:
    """Return the active ``Principal`` and assert it holds all ``required_scopes``."""
    principal = _current_principal.get()
    if principal is None:
        raise PermissionError("Unauthenticated MCP request")
    missing = [s for s in required_scopes if s not in principal.scopes]
    if missing:
        raise PermissionError(f"Insufficient scope: missing {', '.join(missing)}")
    return principal


def create_mcp_server() -> MCPServer:
    """Create the stateless Dalton ``MCPServer`` with service instructions and core tools.

    User/lead decision #1: every tool is annotated ``readOnlyHint=True`` and
    ``destructiveHint=False``.
    """
    server = MCPServer(
        name="dalton",
        instructions=MCP_SERVER_INSTRUCTIONS,
    )

    @server.tool(
        name="get_account_context",
        description="返回当前已授权账号的身份层级、授予的权限范围与连接状态（只读自检工具）。",
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    async def get_account_context() -> dict[str, Any]:
        """Return authenticated caller tier, granted scopes, and grant identifier."""
        principal = require_mcp_principal("agent:read")
        tier = await get_user_tier(principal.user_id)
        return {
            "user_id": principal.user_id,
            "tier": tier,
            "auth": principal.auth,
            "client_id": principal.client_id,
            "scopes": list(principal.scopes),
            "grant_id": current_mcp_grant_id(),
        }

    from src.dalton.mcp_gateway.agent_tools import register_agent_tools
    from src.dalton.mcp_gateway.agent_tools_more import register_more_agent_tools
    from src.dalton.mcp_gateway.data_tools import register_data_tools

    register_agent_tools(server)
    register_more_agent_tools(server)
    register_data_tools(server)

    return server


def get_mcp_server() -> MCPServer:
    """Return the process-level ``MCPServer`` instance."""
    global _mcp_server_singleton
    if _mcp_server_singleton is None:
        _mcp_server_singleton = create_mcp_server()
    return _mcp_server_singleton


def _build_www_authenticate_header(*, error: str | None = None) -> str:
    base = get_mcp_public_base_url()
    parts: list[str] = []
    if error:
        parts.append(f'error="{error}"')
    if base:
        parts.append(
            f'resource_metadata="{base}/.well-known/oauth-protected-resource/mcp"'
        )
    parts.append(f'scope="{" ".join(MCP_RESOURCE_SCOPES)}"')
    return "Bearer " + ", ".join(parts)


def _get_header(scope: Scope, target: bytes) -> str | None:
    for raw_name, raw_val in scope.get("headers", ()):
        if raw_name.lower() == target:
            return raw_val.decode("latin-1").strip()
    return None


def _extract_bearer_token(scope: Scope) -> str | None:
    val = _get_header(scope, b"authorization")
    if not val:
        return None
    scheme, _, token = val.partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        return token.strip()
    return None


def _is_origin_allowed(origin: str) -> bool:
    """Return True iff browser ``Origin`` matches an explicit allowed origin."""
    cleaned = origin.strip().rstrip("/")
    if not cleaned or cleaned.lower() == "null":
        return False
    allowed: set[str] = set()
    base = get_mcp_public_base_url()
    if base:
        allowed.add(base)
    for item in get_allowed_origins():
        norm = str(item or "").strip().rstrip("/")
        if norm and norm != "*":
            allowed.add(norm)
    return cleaned in allowed



def _log_rejected_oauth_token(token: str, reason: str, scope: Scope) -> None:
    """Say why a client's OAuth token was refused; the 401 body alone never reaches us.

    Logs only unverified, non-secret claims (never the token or its signature).
    """
    try:
        import jwt

        claims = jwt.decode(token, options={"verify_signature": False})
    except Exception:
        claims = {}
    sid = str(claims.get("sid") or "")
    logger.warning(
        "MCP OAuth token rejected: reason=%s client_id=%s sid=%s iat=%s exp=%s aud=%s ua=%s",
        reason,
        claims.get("client_id"),
        sid[:8],
        claims.get("iat"),
        claims.get("exp"),
        claims.get("aud"),
        (_get_header(scope, b"user-agent") or "")[:80],
    )

def _new_stateless_session_manager(server: MCPServer) -> StreamableHTTPSessionManager:
    return StreamableHTTPSessionManager(
        app=server._lowlevel_server,
        event_store=None,
        json_response=True,
        stateless=True,
        security_settings=_STATELESS_TRANSPORT_SECURITY,
    )


class McpConsentCspMiddleware:
    """Ensure `/oauth/mcp/consent` (including trailing slashes/subpaths) carries frame-ancestors 'none'."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        norm_path = scope.get("path", "").rstrip("/").lower()
        if norm_path != "/oauth/mcp/consent" and not norm_path.startswith("/oauth/mcp/consent/"):
            await self.app(scope, receive, send)
            return

        async def _send_with_csp(message: Message) -> None:
            if message["type"] == "http.response.start":
                raw_headers = list(message.get("headers", []))
                lower_names = {k.lower() for k, _ in raw_headers}
                if b"content-security-policy" not in lower_names:
                    raw_headers.append(
                        (b"content-security-policy", b"frame-ancestors 'none'")
                    )
                if b"x-frame-options" not in lower_names:
                    raw_headers.append((b"x-frame-options", b"DENY"))
                message["headers"] = raw_headers
            await send(message)

        await self.app(scope, receive, _send_with_csp)


class McpGatewayASGIApp:
    """ASGI endpoint for `/mcp` enforcing Origin policy, dedicated OAuth 2.1 verification, and `Principal` context."""

    def __init__(self, server: MCPServer | None = None) -> None:
        self._server = server

    def _resolve_server(self) -> MCPServer:
        return self._server if self._server is not None else get_mcp_server()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return

        if not has_capability(CapabilityId.MCP_GATEWAY):
            resp = JSONResponse(status_code=404, content={"detail": "Not Found"})
            await resp(scope, receive, send)
            return

        # Enforce HTTPS-only configured gateway URL before handling requests.
        try:
            validate_mcp_public_base_url()
        except ValueError:
            resp = JSONResponse(
                status_code=503,
                content={
                    "error": "server_error",
                    "error_description": "MCP gateway requires an https:// DALTON_PUBLIC_URL",
                },
                headers={"Cache-Control": "no-store"},
            )
            await resp(scope, receive, send)
            return

        # Reject requests carrying a disallowed Origin header; requests with no Origin
        # (native CLI clients, server-to-server clients) pass normally.
        origin = _get_header(scope, b"origin")
        if origin is not None and not _is_origin_allowed(origin):
            resp = JSONResponse(
                status_code=403,
                content={
                    "error": "forbidden_origin",
                    "error_description": "Origin is not allowed for /mcp",
                },
                headers={"Cache-Control": "no-store"},
            )
            await resp(scope, receive, send)
            return

        token = _extract_bearer_token(scope)
        if not token:
            if scope.get("method") == "POST":
                logger.info(
                    "MCP request without bearer token: ua=%s",
                    (_get_header(scope, b"user-agent") or "")[:80],
                )
            resp = JSONResponse(
                status_code=401,
                content={"error": "invalid_token", "error_description": "Missing Bearer access token"},
                headers={
                    "WWW-Authenticate": _build_www_authenticate_header(),
                    "Cache-Control": "no-store",
                },
            )
            await resp(scope, receive, send)
            return

        grant_id_val: str | None = None
        if is_mcp_pat(token):
            try:
                pat_principal = await verify_mcp_pat(token)
            except HTTPException as exc:
                if exc.status_code == 503:
                    headers = dict(exc.headers or {})
                    resp = JSONResponse(
                        status_code=503,
                        content={"detail": exc.detail},
                        headers=headers,
                    )
                elif exc.status_code == 403:
                    resp = JSONResponse(
                        status_code=403,
                        content={
                            "error": "access_denied",
                            "error_description": "Caller identity is not permitted",
                        },
                        headers={"Cache-Control": "no-store"},
                    )
                else:
                    resp = JSONResponse(
                        status_code=401,
                        content={
                            "error": "invalid_token",
                            "error_description": "Access token is invalid, expired, or revoked",
                        },
                        headers={
                            "WWW-Authenticate": _build_www_authenticate_header(error="invalid_token"),
                            "Cache-Control": "no-store",
                        },
                    )
                await resp(scope, receive, send)
                return

            if is_company_system_user(pat_principal.user_id) or is_holder(pat_principal.user_id):
                resp = JSONResponse(
                    status_code=403,
                    content={"error": "access_denied", "error_description": "Caller identity is not permitted"},
                    headers={"Cache-Control": "no-store"},
                )
                await resp(scope, receive, send)
                return

            principal = Principal(
                user_id=pat_principal.user_id,
                auth="pat",
                client_id=None,
                scopes=pat_principal.scopes,
            )
        else:
            try:
                oauth_principal = await verify_mcp_access_token(token)
            except HTTPException as exc:
                if exc.status_code != 503:
                    _log_rejected_oauth_token(token, str(exc.detail), scope)
                if exc.status_code == 503:
                    headers = dict(exc.headers or {})
                    resp = JSONResponse(
                        status_code=503,
                        content={"detail": exc.detail},
                        headers=headers,
                    )
                else:
                    resp = JSONResponse(
                        status_code=401,
                        content={
                            "error": "invalid_token",
                            "error_description": "Access token is invalid, expired, or revoked",
                        },
                        headers={
                            "WWW-Authenticate": _build_www_authenticate_header(error="invalid_token"),
                            "Cache-Control": "no-store",
                        },
                    )
                await resp(scope, receive, send)
                return

            # Defense-in-depth exact audience assertion.
            expected_resource = get_mcp_resource_url()
            if not expected_resource or oauth_principal.audience != expected_resource:
                _log_rejected_oauth_token(token, "audience mismatch", scope)
                resp = JSONResponse(
                    status_code=401,
                    content={
                        "error": "invalid_token",
                        "error_description": "Token audience does not match MCP resource URL",
                    },
                    headers={
                        "WWW-Authenticate": _build_www_authenticate_header(error="invalid_token"),
                        "Cache-Control": "no-store",
                    },
                )
                await resp(scope, receive, send)
                return

            if is_company_system_user(oauth_principal.user_id) or is_holder(oauth_principal.user_id):
                resp = JSONResponse(
                    status_code=403,
                    content={"error": "access_denied", "error_description": "Caller identity is not permitted"},
                    headers={"Cache-Control": "no-store"},
                )
                await resp(scope, receive, send)
                return

            principal = Principal(
                user_id=oauth_principal.user_id,
                auth="oauth",
                client_id=oauth_principal.client_id,
                scopes=oauth_principal.scopes,
            )
            grant_id_val = oauth_principal.sid

        try:
            await admit_caller(Request(scope), principal.user_id)
        except HTTPException as exc:
            headers = dict(exc.headers or {})
            headers.setdefault("Cache-Control", "no-store")
            if isinstance(exc.detail, dict):
                error_code = str(exc.detail.get("type") or "access_denied")
                error_desc = str(exc.detail.get("message") or "Account access denied")
                content: dict[str, Any] = {
                    "error": error_code,
                    "error_description": error_desc,
                    "detail": exc.detail,
                }
            else:
                content = {
                    "error": "access_denied",
                    "error_description": str(exc.detail or "Account access denied"),
                }
            resp = JSONResponse(
                status_code=exc.status_code,
                content=content,
                headers=headers,
            )
            await resp(scope, receive, send)
            return

        resolved_ip = extract_client_ip(Request(scope))
        caller_ip = (
            None
            if not resolved_ip or resolved_ip == "unknown"
            else resolved_ip[:128]
        )

        p_tok = _current_principal.set(principal)
        g_tok = _current_grant_id.set(grant_id_val)
        ip_tok = _current_caller_ip.set(caller_ip)
        try:
            server = self._resolve_server()
            active_mgr = _active_session_manager
            if (
                active_mgr is not None
                and active_mgr.app is server._lowlevel_server
                and active_mgr._task_group is not None
            ):
                await active_mgr.handle_request(scope, receive, send)
            else:
                # Fallback for unit tests or contexts where FastAPI lifespan wasn't entered.
                fallback_mgr = _new_stateless_session_manager(server)
                async with fallback_mgr.run():
                    await fallback_mgr.handle_request(scope, receive, send)
        finally:
            _current_principal.reset(p_tok)
            _current_grant_id.reset(g_tok)
            _current_caller_ip.reset(ip_tok)


@contextlib.asynccontextmanager
async def mcp_gateway_lifespan() -> AsyncIterator[None]:
    """Validate HTTPS gateway URL and run the shared stateless ``StreamableHTTPSessionManager``."""
    global _active_session_manager
    if not has_capability(CapabilityId.MCP_GATEWAY):
        yield
        return

    # Fail fast at startup if MCP_GATEWAY is enabled without a valid https:// public URL.
    validate_mcp_public_base_url()

    server = get_mcp_server()
    manager = _new_stateless_session_manager(server)
    async with manager.run():
        _active_session_manager = manager
        try:
            yield
        finally:
            _active_session_manager = None


def mount_mcp_gateway(app: FastAPI, *, server: MCPServer | None = None) -> None:
    """Mount OAuth 2.1 routes, PAT routes, grant management routes, `/mcp`, and consent CSP middleware on ``app``."""
    app.add_middleware(McpConsentCspMiddleware)
    app.include_router(build_oauth_router())
    app.include_router(build_pat_router())
    endpoint = McpGatewayASGIApp(server=server)
    app.router.routes.append(
        Route("/mcp", endpoint=endpoint, methods=["GET", "POST", "DELETE", "OPTIONS"])
    )
    app.router.routes.append(
        Route("/mcp/", endpoint=endpoint, methods=["GET", "POST", "DELETE", "OPTIONS"])
    )


__all__ = [
    "MCP_SERVER_INSTRUCTIONS",
    "McpConsentCspMiddleware",
    "McpGatewayASGIApp",
    "create_mcp_server",
    "current_mcp_caller_ip",
    "current_mcp_grant_id",
    "current_mcp_principal",
    "get_mcp_server",
    "mcp_gateway_lifespan",
    "mount_mcp_gateway",
    "require_mcp_principal",
]
