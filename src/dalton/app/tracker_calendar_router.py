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
    require_capability,
    require_capability_dep,
)
from src.dalton.database import user_integrations as integrations_db
from src.dalton.database.user_integrations import IntegrationStatus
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
    resolve_tracker_calendar_target_id,
)
from src.dalton.sandbox_caller_identity import verify_caller_token
from src.dalton.settings import (
    get_dalton_bridge_admin_token,
    get_dalton_gcal_backend,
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


class ReconcileAckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purge_ids: list[str] | None = None
    calendar_id: str | None = None


class LegacyDeleteLeaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    calendar_id: str = ""
    event_id: str
    ttl_s: float = Field(default=35.0, ge=5.0, le=120.0)
    action: str = "acquire"
    lease_id: str | None = None


class LegacyDeleteReleaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lease_id: str
    calendar_id: str = ""
    reconciled: bool = False


def get_router_tracker_google_client() -> GoogleCalendarClientProtocol:
    return get_google_calendar_client()


def get_router_tracker_oauth_client() -> GoogleOAuthClientProtocol:
    return get_google_oauth_client()


def get_router_legacy_gws_http_client() -> Any:
    return None


def _verify_bridge_token(request: Request) -> None:
    expected = get_dalton_bridge_admin_token()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "bridge_token_not_configured",
                "message": "DALTON_BRIDGE_ADMIN_TOKEN is not configured.",
            },
        )
    supplied = str(request.headers.get("x-dalton-bridge-token") or "").strip()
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


async def _evaluate_tracker_reconcile_state(owner_id: str) -> dict[str, Any]:
    """Compute authoritative tracker calendar reconcile & reconnect state for ``owner_id``."""
    pending_ledgers = await integrations_db.list_pending_tracker_reconcile_ledgers(owner_id)
    pending_purge_ids = [r["purge_id"] for r in pending_ledgers]
    pending_calendar_ids = sorted(
        {
            str(r["tracker_calendar_id"]).strip()
            for r in pending_ledgers
            if r.get("tracker_calendar_id")
        }
    )
    any_running = any(
        str(r.get("local_purge_status") or "").strip().lower() == "running"
        for r in pending_ledgers
    )
    conn_row = await integrations_db.get_connection(
        owner_id, "google", "calendar", decrypt_tokens=False
    )
    owner_connected = (
        conn_row is not None and conn_row.status == IntegrationStatus.CONNECTED
    )
    connected_cal_id = (
        resolve_tracker_calendar_target_id(conn_row) if owner_connected else ""
    )
    reconnected_same_calendar = bool(
        owner_connected
        and connected_cal_id
        and (
            not pending_calendar_ids
            or all(cid == connected_cal_id for cid in pending_calendar_ids)
        )
    )
    needed = bool(pending_purge_ids)
    return {
        "pending_ledgers": pending_ledgers,
        "pending_purge_ids": pending_purge_ids,
        "pending_calendar_ids": pending_calendar_ids,
        "any_running": any_running,
        "owner_connected": owner_connected,
        "connected_cal_id": connected_cal_id,
        "reconnected_same_calendar": reconnected_same_calendar,
        "needed": needed,
        "can_reconcile_and_ack": needed and (not any_running) and reconnected_same_calendar,
    }


@router.post("/tracker-calendar")
async def tracker_calendar_mcp_endpoint(
    body: TrackerCalendarRequest,
    request: Request,
) -> JSONResponse:
    """Server-side gate for Richard earnings tracker calendar calls (§5.3)."""
    if not is_dalton_enabled():
        raise HTTPException(status_code=404, detail="Dalton mode disabled")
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
        if operation == "delete_event":
            rec_state = await _evaluate_tracker_reconcile_state(owner_id)
            if rec_state["needed"] and not rec_state["can_reconcile_and_ack"]:
                return JSONResponse(
                    status_code=200,
                    content={
                        "payload": {
                            "ok": False,
                            "status": "tracker_reconcile_owner_disconnected",
                            "error_code": "tracker_reconcile_owner_disconnected",
                            "error_category": "权限或额度",
                            "error": "财报属主已断开且尚未重连原日历，暂不删除该日历上的受管日程。",
                        },
                        "calendar_id": "",
                    },
                    headers=_NO_STORE_HEADERS,
                )
        raw_tok = str(request.headers.get("x-dalton-caller-token") or "").strip() or None
        payload, calendar_id = await execute_tracker_calendar_legacy_gws(
            operation=operation,
            arguments=body.arguments,
            eff_timeout=body.timeout_s,
            http_client=get_router_legacy_gws_http_client(),
            raw_caller_token=raw_tok,
        )

    return JSONResponse(
        status_code=200,
        content={"payload": payload, "calendar_id": calendar_id},
        headers=_NO_STORE_HEADERS,
    )


@router.get("/tracker-calendar/reconcile-status")
async def tracker_calendar_reconcile_status_endpoint(
    request: Request,
) -> JSONResponse:
    """Read-only endpoint reporting whether the tracker owner has pending post-disconnect reconcile.

    Available under both ``legacy_gws`` and ``official_mcp`` without altering regular
    ``legacy_gws`` direct-host calendar calls. When ``DALTON_TRACKER_CALENDAR_OWNER_ID``
    is unset, returns ``tracker_reconcile_needed: False`` so unconfigured deployments stay unblocked.
    """
    if not is_dalton_enabled():
        raise HTTPException(status_code=404, detail="Dalton mode disabled")
    require_capability(CapabilityId.FUND_AUTOMATIONS)

    _verify_bridge_token(request)
    claims = _verify_raw_caller_token(request)

    owner_id = get_tracker_calendar_owner_id()
    if not owner_id:
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "status": "ok",
                "data": {
                    "tracker_reconcile_needed": False,
                    "pending_purge_ids": [],
                    "pending_calendar_ids": [],
                    "owner_reconnected": False,
                    "connected_calendar_id": None,
                    "can_reconcile_and_ack": False,
                },
            },
            headers=_NO_STORE_HEADERS,
        )
    if claims["user"].strip().lower() != owner_id.lower():
        raise HTTPException(
            status_code=403,
            detail={
                "code": "tracker_owner_mismatch",
                "message": "Caller is not the configured tracker calendar owner.",
            },
        )
    rec_state = await _evaluate_tracker_reconcile_state(owner_id)
    return JSONResponse(
        status_code=200,
        content={
            "ok": True,
            "status": "ok",
            "data": {
                "tracker_reconcile_needed": rec_state["needed"],
                "pending_purge_ids": rec_state["pending_purge_ids"],
                "pending_calendar_ids": rec_state["pending_calendar_ids"],
                "owner_reconnected": rec_state["owner_connected"],
                "connected_calendar_id": rec_state["connected_cal_id"] or None,
                "can_reconcile_and_ack": rec_state["can_reconcile_and_ack"],
            },
        },
        headers=_NO_STORE_HEADERS,
    )


@router.post("/tracker-calendar/reconcile-ack")
async def tracker_calendar_reconcile_ack_endpoint(
    request: Request,
    body: ReconcileAckRequest | None = None,
) -> JSONResponse:
    """Acknowledge that the weekly scan completed post-disconnect calendar reconciliation.

    Requires the tracker owner to be actively reconnected to the same Google Calendar ID
    bound on the pending purge ledger(s), and clears ONLY the ``purge_ids`` observed when
    ``reconcile-status`` was queried (when provided) so newer disconnects are never dropped.
    """
    if not is_dalton_enabled():
        raise HTTPException(status_code=404, detail="Dalton mode disabled")
    require_capability(CapabilityId.FUND_AUTOMATIONS)

    _verify_bridge_token(request)
    claims = _verify_raw_caller_token(request)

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
    if claims["run_origin"] != "automation":
        raise HTTPException(
            status_code=403,
            detail={
                "code": "not_automation_run",
                "message": "Reconcile acknowledgement requires an active automation run.",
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
                "message": "Caller execution identity is not an active tracker automation run.",
            },
        )

    conn_row = await integrations_db.get_connection(
        owner_id, "google", "calendar", decrypt_tokens=False
    )
    owner_connected = (
        conn_row is not None and conn_row.status == IntegrationStatus.CONNECTED
    )
    connected_cal_id = (
        resolve_tracker_calendar_target_id(conn_row) if owner_connected else ""
    )
    if not owner_connected or not connected_cal_id:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "tracker_owner_not_reconnected",
                "message": "财报属主尚未重新连接原 Google 日历，暂不能确认清理完成。",
            },
        )

    req_cal_id = (
        str(body.calendar_id).strip()
        if body is not None and body.calendar_id is not None and str(body.calendar_id).strip()
        else None
    )
    if req_cal_id and req_cal_id != connected_cal_id:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "tracker_calendar_mismatch",
                "message": "当前重连的日历与待核对的原日历不一致，暂不能确认清理完成。",
            },
        )

    req_purge_ids = (
        {str(pid).strip() for pid in body.purge_ids if str(pid).strip()}
        if body is not None and body.purge_ids is not None
        else set()
    )
    if not req_purge_ids:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "purge_ids_required",
                "message": "确认对账完成必须提供先前查询得到的非空 purge_ids。",
            },
        )

    pending_ledgers = await integrations_db.list_pending_tracker_reconcile_ledgers(owner_id)
    candidate_ledgers = [r for r in pending_ledgers if r["purge_id"] in req_purge_ids]
    running_targets = [
        r
        for r in candidate_ledgers
        if str(r.get("local_purge_status") or "").strip().lower() == "running"
    ]
    if running_targets:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "tracker_purge_still_running",
                "message": "目标断开清除任务仍在执行中，暂不能确认对账完成。",
            },
        )
    mismatched = [
        r
        for r in candidate_ledgers
        if r.get("tracker_calendar_id") and r["tracker_calendar_id"] != connected_cal_id
    ]
    eligible_ids = [
        r["purge_id"]
        for r in candidate_ledgers
        if not r.get("tracker_calendar_id") or r["tracker_calendar_id"] == connected_cal_id
    ]
    if mismatched and not eligible_ids:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "tracker_calendar_mismatch",
                "message": "待核对记录绑定的原日历与当前重连日历不一致，暂不能确认清理完成。",
            },
        )

    cleared_count = await integrations_db.clear_pending_tracker_reconcile(
        owner_id,
        purge_ids=eligible_ids,
    )
    return JSONResponse(
        status_code=200,
        content={
            "ok": True,
            "status": "ok",
            "data": {
                "tracker_reconcile_cleared": True,
                "cleared_count": cleared_count,
                "cleared_purge_ids": eligible_ids,
            },
        },
        headers=_NO_STORE_HEADERS,
    )


@router.post("/tracker-calendar/legacy-delete-lease")
async def tracker_calendar_legacy_delete_lease_endpoint(
    body: LegacyDeleteLeaseRequest,
    request: Request,
) -> JSONResponse:
    """Atomically coordinate a ``legacy_gws`` ``events delete`` against disconnect registration.

    Called by ``researchdata_bridge`` right after ``events get`` confirms a tracker event and
    immediately before ``events delete``. Acquires the shared per-owner/per-calendar lock so
    a disconnect registered concurrently either blocks this lease or revokes & drains it.
    """
    if not is_dalton_enabled():
        raise HTTPException(status_code=404, detail="Dalton mode disabled")
    require_capability(CapabilityId.FUND_AUTOMATIONS)

    _verify_bridge_token(request)
    claims = _verify_raw_caller_token(request)

    owner_id = get_tracker_calendar_owner_id()
    if not owner_id:
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "status": "ok",
                "data": {"allowed": True, "lease_id": None},
            },
            headers=_NO_STORE_HEADERS,
        )
    if claims["user"].strip().lower() != owner_id.lower():
        raise HTTPException(
            status_code=403,
            detail={
                "code": "tracker_owner_mismatch",
                "message": "Caller is not the configured tracker calendar owner.",
            },
        )

    eff_action = str(body.action or "acquire").strip().lower()
    if eff_action not in ("acquire", "start"):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "invalid_lease_action",
                "message": "action must be 'acquire' or 'start'.",
            },
        )
    if eff_action == "start":
        if not body.lease_id or not str(body.lease_id).strip():
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "missing_lease_id",
                    "message": "lease_id is required when action='start'.",
                },
            )
        res = await integrations_db.start_tracker_calendar_delete_lease(
            lease_id=str(body.lease_id).strip(),
            owner_user_id=owner_id,
            calendar_id=str(body.calendar_id or "").strip(),
        )
    else:
        res = await integrations_db.acquire_tracker_calendar_delete_lease(
            owner_user_id=owner_id,
            calendar_id=str(body.calendar_id or "").strip(),
            event_id=str(body.event_id or "").strip(),
            ttl_seconds=float(body.ttl_s),
        )
    if res.get("allowed") is not True:
        return JSONResponse(
            status_code=200,
            content={
                "ok": False,
                "status": "tracker_reconcile_owner_disconnected",
                "error_code": "tracker_reconcile_owner_disconnected",
                "error_category": "权限或额度",
                "error": "财报属主已断开且尚未重连原日历，暂不删除该日历上的受管日程。",
            },
            headers=_NO_STORE_HEADERS,
        )
    data_out: dict[str, Any] = {
        "allowed": True,
        "lease_id": res.get("lease_id"),
        "expires_at": res.get("expires_at"),
    }
    if res.get("started_at") is not None:
        data_out["started_at"] = res.get("started_at")
    return JSONResponse(
        status_code=200,
        content={
            "ok": True,
            "status": "ok",
            "data": data_out,
        },
        headers=_NO_STORE_HEADERS,
    )


@router.post("/tracker-calendar/legacy-delete-release")
async def tracker_calendar_legacy_delete_release_endpoint(
    body: LegacyDeleteReleaseRequest,
    request: Request,
) -> JSONResponse:
    """Release an active or revoked ``legacy_gws`` delete lease after ``events delete`` ends."""
    if not is_dalton_enabled():
        raise HTTPException(status_code=404, detail="Dalton mode disabled")
    require_capability(CapabilityId.FUND_AUTOMATIONS)

    _verify_bridge_token(request)
    has_caller_tok = bool(str(request.headers.get("x-dalton-caller-token") or "").strip())
    claims: dict[str, str] | None = None
    if has_caller_tok or not body.reconciled:
        claims = _verify_raw_caller_token(request)

    owner_id = get_tracker_calendar_owner_id()
    if not owner_id:
        return JSONResponse(
            status_code=200,
            content={"ok": True, "status": "ok", "data": {"released": False}},
            headers=_NO_STORE_HEADERS,
        )
    if claims is not None and claims["user"].strip().lower() != owner_id.lower():
        raise HTTPException(
            status_code=403,
            detail={
                "code": "tracker_owner_mismatch",
                "message": "Caller is not the configured tracker calendar owner.",
            },
        )
    released = await integrations_db.release_tracker_calendar_delete_lease(
        lease_id=str(body.lease_id or "").strip(),
        owner_user_id=owner_id,
    )
    return JSONResponse(
        status_code=200,
        content={"ok": True, "status": "ok", "data": {"released": released}},
        headers=_NO_STORE_HEADERS,
    )


__all__ = [
    "LegacyDeleteLeaseRequest",
    "LegacyDeleteReleaseRequest",
    "TrackerCalendarRequest",
    "get_router_legacy_gws_http_client",
    "get_router_tracker_google_client",
    "get_router_tracker_oauth_client",
    "router",
    "tracker_calendar_legacy_delete_lease_endpoint",
    "tracker_calendar_legacy_delete_release_endpoint",
    "tracker_calendar_mcp_endpoint",
    "tracker_calendar_reconcile_ack_endpoint",
    "tracker_calendar_reconcile_status_endpoint",
]
