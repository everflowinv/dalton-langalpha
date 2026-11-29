"""Backend gate for dedicated earnings tracker calendar (``POST /api/v1/dalton/mcp/tracker-calendar``).

Authenticates via ``X-Dalton-Bridge-Token`` and independently verifies the raw
``X-Dalton-Caller-Token`` HMAC signature (§5.3). Never logs tokens or event bodies.
"""

from __future__ import annotations

import hmac
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from src.dalton.capabilities import (
    CapabilityId,
    ConnectorCutoverState,
    require_capability,
    require_capability_dep,
    resolve_connector_cutover_state,
)
from src.dalton.integrations.google_calendar import (
    GoogleCalendarClientProtocol,
    get_google_calendar_client,
)
from src.dalton.integrations.oauth_clients import (
    GoogleOAuthClientProtocol,
    get_google_oauth_client,
)
from src.dalton.integrations.tracker_calendar import (
    TRACKER_ALLOWED_OPERATIONS,
    authorize_tracker_calendar_execution,
    execute_tracker_calendar_legacy_gws,
    execute_tracker_calendar_official_mcp,
    is_valid_tracker_automation_id,
)
from src.dalton.profile import is_core_profile
from src.dalton.sandbox_caller_identity import verify_caller_token
from src.dalton.settings import (
    get_dalton_bridge_admin_token,
    get_dalton_gcal_backend,
    get_dalton_research_admin_token,
    get_tracker_calendar_automation_id,
    get_tracker_calendar_owner_id,
    is_dalton_enabled,
)

logger = logging.getLogger(__name__)

_NO_STORE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
}

router = APIRouter(
    prefix="/api/v1/dalton/mcp",
    tags=["Dalton Tracker Calendar"],
    dependencies=[Depends(require_capability_dep(CapabilityId.FUND_AUTOMATIONS))],
)


class TrackerCalendarRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    timeout_s: float = Field(default=25.0, ge=1.0, le=300.0)


def get_router_tracker_google_client() -> GoogleCalendarClientProtocol:
    return get_google_calendar_client()


def get_router_tracker_oauth_client() -> GoogleOAuthClientProtocol:
    return get_google_oauth_client()


def get_router_legacy_gws_http_client() -> Any:
    return None


def _extract_admin_header_token(request: Request) -> str:
    for hdr in ("x-dalton-research-admin-token", "x-dalton-bridge-token"):
        val = str(request.headers.get(hdr) or "").strip()
        if val:
            return val
    auth = str(request.headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _verify_bridge_token(request: Request) -> None:
    cutover_state = resolve_connector_cutover_state()
    if cutover_state is ConnectorCutoverState.CUTOVER_MODE_CONFLICT:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "cutover_mode_conflict",
                "error_code": "cutover_mode_conflict",
                "message": "Conflicting research bridge cutover configuration (cutover_mode_conflict).",
            },
        )
    if cutover_state in (
        ConnectorCutoverState.B4_FORWARDING,
        ConnectorCutoverState.B4_DISCORD_ONLY,
    ):
        expected = get_dalton_research_admin_token()
        if not expected:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "research_admin_token_not_configured",
                    "message": "DALTON_RESEARCH_ADMIN_TOKEN is not configured.",
                },
            )
        supplied = _extract_admin_header_token(request)
        if not supplied or not hmac.compare_digest(supplied, expected):
            raise HTTPException(
                status_code=401,
                detail={
                    "code": "invalid_bridge_token",
                    "message": "Invalid or missing research admin token.",
                },
            )
        return
    expected = get_dalton_bridge_admin_token()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "bridge_token_not_configured",
                "message": "DALTON_BRIDGE_ADMIN_TOKEN is not configured.",
            },
        )
    supplied = _extract_admin_header_token(request)
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise HTTPException(
            status_code=401,
            detail={
                "code": "invalid_bridge_token",
                "message": "Invalid or missing bridge token.",
            },
        )


def _verify_raw_caller_token(request: Request) -> dict[str, str]:
    scope = str(request.headers.get("x-dalton-caller-scope") or "").strip().lower()
    raw_token = str(request.headers.get("x-dalton-caller-token") or "").strip()
    if scope != "per-request" or not raw_token:
        raise HTTPException(
            status_code=401,
            detail={
                "code": "invalid_caller_token",
                "message": "Valid per-request X-Dalton-Caller-Token is required.",
            },
        )
    claims = verify_caller_token(raw_token)
    if claims is None:
        raise HTTPException(
            status_code=401,
            detail={
                "code": "invalid_caller_token",
                "message": "Caller token signature is invalid or expired.",
            },
        )
    return claims


@router.post("/tracker-calendar")
async def tracker_calendar_mcp_endpoint(
    body: TrackerCalendarRequest,
    request: Request,
) -> JSONResponse:
    """Server-side gate for Richard earnings tracker calendar calls (§5.3)."""
    if not is_dalton_enabled():
        raise HTTPException(status_code=404, detail="Dalton mode disabled")
    if is_core_profile():
        raise HTTPException(
            status_code=403,
            detail={
                "code": "tracker_calendar_write_not_allowed",
                "message": "Standalone core profile does not enable tracker calendar automation routing.",
            },
        )
    require_capability(CapabilityId.FUND_AUTOMATIONS)

    _verify_bridge_token(request)
    claims = _verify_raw_caller_token(request)

    operation = str(body.operation or "").strip()
    if operation not in TRACKER_ALLOWED_OPERATIONS:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "invalid_operation",
                "message": "Unsupported tracker calendar operation.",
            },
        )

    try:
        backend_mode = get_dalton_gcal_backend()
    except ValueError:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "invalid_gcal_backend",
                "message": "DALTON_GCAL_BACKEND has an unsupported value.",
            },
        ) from None

    owner_id = get_tracker_calendar_owner_id()
    if not owner_id:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "tracker_owner_not_configured",
                "message": "DALTON_TRACKER_CALENDAR_OWNER_ID is not configured.",
            },
        )
    if claims["user"].strip().lower() != owner_id.lower():
        raise HTTPException(
            status_code=403,
            detail={
                "code": "tracker_owner_mismatch",
                "message": "Caller is not the configured tracker calendar owner.",
            },
        )

    configured_auto_id = get_tracker_calendar_automation_id()
    if backend_mode == "official_mcp" and not is_valid_tracker_automation_id(configured_auto_id):
        raise HTTPException(
            status_code=503,
            detail={
                "code": "tracker_automation_not_configured",
                "message": "DALTON_TRACKER_CALENDAR_AUTOMATION_ID must be a valid UUID under official_mcp.",
            },
        )

    if operation != "health_check":
        if claims["run_origin"] != "automation":
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "not_automation_run",
                    "message": "Tracker calendar operations require an active automation run.",
                },
            )
        authz = await authorize_tracker_calendar_execution(
            user_id=claims["user"],
            workspace_id=claims["workspace"],
            thread_id=claims["thread"],
            run_id=claims["run_id"],
            automation_id=claims["turn_origin_automation_id"],
            execution_id=claims["automation_execution_id"],
        )
        if authz.get("ok") is not True:
            err_code = str(authz.get("code") or "execution_not_authorized")
            status_code = 503 if err_code == "tracker_automation_not_configured" else 403
            raise HTTPException(
                status_code=status_code,
                detail={
                    "code": err_code,
                    "message": (
                        "DALTON_TRACKER_CALENDAR_AUTOMATION_ID must be a valid UUID."
                        if err_code == "tracker_automation_not_configured"
                        else "Caller execution identity is not an active tracker automation run."
                    ),
                },
            )

    if backend_mode == "official_mcp":
        payload, calendar_id = await execute_tracker_calendar_official_mcp(
            owner_id=owner_id,
            operation=operation,
            arguments=body.arguments,
            google_client=get_router_tracker_google_client(),
            oauth_client=get_router_tracker_oauth_client(),
        )
    else:
        payload, calendar_id = await execute_tracker_calendar_legacy_gws(
            operation=operation,
            arguments=body.arguments,
            eff_timeout=body.timeout_s,
            http_client=get_router_legacy_gws_http_client(),
        )
        if isinstance(payload, dict) and (
            payload.get("error_code") == "cutover_mode_conflict"
            or payload.get("status") == "cutover_mode_conflict"
        ):
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "cutover_mode_conflict",
                    "error_code": "cutover_mode_conflict",
                    "message": str(
                        payload.get("hint")
                        or payload.get("error")
                        or "Conflicting research bridge cutover configuration (cutover_mode_conflict)."
                    ),
                },
            )

    return JSONResponse(
        status_code=200,
        content={"payload": payload, "calendar_id": calendar_id},
        headers=_NO_STORE_HEADERS,
    )


__all__ = [
    "TrackerCalendarRequest",
    "get_router_legacy_gws_http_client",
    "get_router_tracker_google_client",
    "get_router_tracker_oauth_client",
    "router",
    "tracker_calendar_mcp_endpoint",
]
