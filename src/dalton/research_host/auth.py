"""Three-class credential verification for ``dalton-research-host`` (§0.2 #2, §2.2 #2).

Strictly separates:
1. Sandbox read-only MCP token (``DALTON_RESEARCH_HOST_TOKEN``) — accepted ONLY on
   ``/mcp/<connector>`` endpoints.
2. Per-request caller identity token (``X-Dalton-Caller-Token`` with
   ``X-Dalton-Caller-Scope: per-request``) — HMAC-SHA256 verified using an HKDF
   subkey derived from the admin secret; invalid/missing tokens fall into the
   anonymous bucket (``verified=False``) and never elevate privileges.
3. Backend-only admin token (``DALTON_RESEARCH_ADMIN_TOKEN``) — accepted ONLY on
   ``/ingest/*`` and ``/admin/*`` endpoints; never accepts the sandbox MCP token.
"""

from __future__ import annotations

from contextvars import ContextVar
import hmac
from dataclasses import dataclass

from fastapi import Request

from src.dalton.sandbox_caller_identity import verify_caller_token as shared_verify_caller_token

CURRENT_CALLER_HEADERS: ContextVar[dict[str, str]] = ContextVar("dalton_caller_headers", default={})
CURRENT_CALLER_IDENTITY: ContextVar[CallerIdentity | None] = ContextVar(
    "dalton_caller_identity", default=None
)


@dataclass(frozen=True)
class CallerIdentity:
    """Verified (or anonymous) per-request caller identity from sandbox headers."""

    verified: bool
    user: str = ""
    workspace: str = ""
    thread: str = ""
    run_origin: str = ""
    tier: str = "external"

    @property
    def is_internal_or_admin(self) -> bool:
        """True only for verified ``admin`` or ``internal`` callers (fail-closed)."""
        return bool(self.verified and self.tier in ("admin", "internal"))

    @property
    def caller_key(self) -> str:
        if self.verified and self.user:
            return f"user:{self.user}"
        return "anonymous"

    @property
    def workspace_caller_key(self) -> str:
        """Workspace-first rate-limit bucket key matching legacy bridge ``_resolve_caller_routing``.

        Precedence: verified ``ws:<workspace>`` -> verified ``user:<user>`` -> ``unsigned``.
        """
        if self.verified:
            if self.workspace:
                return f"ws:{self.workspace}"
            if self.user:
                return f"user:{self.user}"
        return "unsigned"

    @property
    def is_automation(self) -> bool:
        return bool(self.verified and self.run_origin == "automation")


def extract_bearer_or_header(request: Request, header_name: str) -> str:
    """Extract token from ``Authorization: Bearer <tok>`` or a dedicated header."""
    auth = request.headers.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get(header_name, "").strip()


def verify_constant_time_token(presented: str, expected: str) -> bool:
    """Fail-closed constant-time token check."""
    if not expected or not presented:
        return False
    return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))


def verify_caller_token(
    token: str,
    *,
    admin_secrets: tuple[str, ...],
    now: float | None = None,
) -> CallerIdentity:
    """Verify ``X-Dalton-Caller-Token`` against one or more candidate admin secrets.

    The check itself is the backend's ``sandbox_caller_identity.verify_caller_token``
    (same HKDF key, strict base64url, finite unexpired ``exp``); any failure is
    the anonymous identity.
    """
    for secret in admin_secrets:
        claims = shared_verify_caller_token(token, admin_token=secret or "", now_ts=now)
        if claims is not None:
            return CallerIdentity(
                verified=True,
                user=claims["user"],
                workspace=claims["workspace"],
                thread=claims["thread"],
                run_origin=claims["run_origin"],
                tier=claims["tier"],
            )
    return CallerIdentity(verified=False)


def resolve_caller_identity(
    request: Request,
    *,
    admin_secrets: tuple[str, ...],
) -> CallerIdentity:
    """Extract and verify per-request caller identity headers (anonymous on mismatch)."""
    scope = request.headers.get("x-dalton-caller-scope", "").strip().lower()
    if scope != "per-request":
        return CallerIdentity(verified=False)
    token = request.headers.get("x-dalton-caller-token", "").strip()
    if not token:
        return CallerIdentity(verified=False)
    return verify_caller_token(token, admin_secrets=admin_secrets)
