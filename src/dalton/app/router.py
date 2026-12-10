"""Dalton HTTP API router (`/api/v1/dalton/*`) for P0.7, P0.8, PK.13, P0N.8, and G2.

Follows `src/server/AGENTS.md` layering: router orchestrates service calls only;
all SQL lives in `src/dalton/database/`.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import os
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.dalton.budget.service import (
    get_budget_settings,
    get_budget_today,
    put_scoped_task_cap,
    remove_scoped_task_cap,
    save_budget_settings,
)
from src.dalton.capabilities import (
    CapabilityId,
    get_capabilities_payload,
    has_capability,
    require_capability,
    require_capability_dep,
)
from src.dalton.services.native_admin import (
    get_native_status,
    run_native_check,
    run_native_retire,
    run_native_restore,
    run_native_sync,
)
from src.dalton.services.openclaw_admin import probe_health
from src.dalton.services.provider_status import (
    get_available_models_report,
    get_providers_status,
    probe_provider,
)
from src.dalton.deployment_credentials.auth import (
    AdminSessionUserId,
    SessionUserId,
    refuse_non_web_session,
    require_deployment_admin_session,
)
from src.dalton.settings import get_dalton_settings, is_dalton_enabled
from src.server.dependencies.principal import CurrentPrincipal
from src.server.utils.api import (
    CurrentUserId,
    get_current_user_id,
    handle_api_exceptions,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/dalton", tags=["Dalton"])


class NativeModelSyncRequest(BaseModel):
    models: list[str] = Field(min_length=1)


class NativeModelKeysRequest(BaseModel):
    keys: list[str] = Field(min_length=1)


class ProviderProbeRequest(BaseModel):
    model_key: str | None = None


class BudgetSettingsUpdateRequest(BaseModel):
    """Fields left out of the request keep their saved values."""

    daily_cap_usd: float | None = Field(default=None, ge=0.0)
    default_task_cap_usd: float | None = Field(default=None, gt=0.0)
    unattended_cash_daily_cap_usd: float | None = Field(default=None, ge=0.0)
    company_unattended_cash_daily_cap_usd: float | None = Field(default=None, ge=0.0)
    new_member_daily_cap_usd: float | None = Field(default=None, ge=0.0)


class TaskCapUpdateRequest(BaseModel):
    cap_usd: float = Field(..., gt=0.0)


class KnowledgeImportRequest(BaseModel):
    content: dict[str, Any]
    reason: str = "Legacy knowledge import"
    evidence_refs: list[Any] = Field(default_factory=list)


class DaltonAutomationWriteRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    workspace_id: str | None = None
    entry: dict[str, Any] | None = None
    spec: dict[str, Any] | None = None


class WorkspaceTrackingUpdateRequest(BaseModel):
    enabled: bool
    tier: str | None = None
    override_pause_versions: dict[str, int] | None = None


class WorkspaceSharingUpdateRequest(BaseModel):
    cos_access: str | None = None
    web_access: str | None = None


class WorkspaceSettingsUpdateRequest(BaseModel):
    team_memory_enabled: bool


class UserSharingUpdateRequest(BaseModel):
    cos_rw_enabled: bool


class UserSettingsUpdateRequest(BaseModel):
    home_team_memory_enabled: bool


class SystemJobToggleRequest(BaseModel):
    enabled: bool | None = None
    notify_routes: list[str] | None = None
    cron_expr: str | None = None
    timezone: str | None = None


class CoverageMutateRequest(BaseModel):
    action: str
    tickers: list[str] | str | None = None
    tier: str | None = None
    snapshot_id: str | None = None
    override_user_pause: bool | None = None


class CoverageGroupPreviewRequest(BaseModel):
    label: str = "未命名规则组"
    criteria: dict[str, Any] = Field(default_factory=dict)
    default_tier: str = "watch"
    auto_refresh: bool = True


class CoverageGroupCreateRequest(BaseModel):
    label: str
    criteria: dict[str, Any] = Field(default_factory=dict)
    default_tier: str = "watch"
    auto_refresh: bool = True
    snapshot_id: str | None = None


class EarningsCalendarMirrorRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    ledger: dict[str, Any] | None = None
    updated: str | None = None
    entries: dict[str, Any] | None = None
    reported: list[Any] | None = None


class CoverageUnitRegisterRequest(BaseModel):
    """`POST /coverage/units` body — normalization and refusal rules live in the service layer."""

    kind: str
    slug: str
    display_name: str = ""
    ticker: str | None = None
    workspace_id: str | None = None
    research_tz: str | None = None


class CoverageUnitBindRequest(BaseModel):
    """`POST /coverage/units/{id}/bind` body — target workspace must be writable and non-Home."""

    workspace_id: str


def _require_dalton_enabled() -> None:
    if not get_dalton_settings().enabled:
        raise HTTPException(status_code=404, detail="Dalton mode disabled")


def _require_pm_user(user_id: str) -> None:
    _require_dalton_enabled()
    from src.dalton.autonomy.system_jobs import require_pm_user

    try:
        require_pm_user(user_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


async def _require_pm_user_async(user_id: str) -> None:
    _require_dalton_enabled()
    from src.dalton.autonomy.system_jobs import require_pm_user_async

    try:
        await require_pm_user_async(user_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


async def _verify_workspace_access(workspace_id: str, user_id: str) -> dict[str, Any]:
    """Verify that ``workspace_id`` belongs to ``user_id`` fail-closed (G2 #2, R4-8, R5-1, P0J §8.1 #14)."""
    _require_dalton_enabled()
    from src.dalton.auth import verify_workspace_access

    return await verify_workspace_access(workspace_id, user_id)


# ---------------------------------------------------------------------------
# Deployment identity. The path stays `/openclaw/health` because real-run
# preflight reads git_sha / is_pm / deployment from it. Broker model sync
# was removed with the ocb-* catalog (OC-5).
# ---------------------------------------------------------------------------


def _is_privileged_supabase_key(key: str) -> bool:
    """Return True if ``key`` is a Supabase secret key or a ``service_role`` JWT."""
    trimmed = key.strip()
    if not trimmed:
        return False
    if trimmed.lower().startswith("sb_secret_"):
        return True
    parts = trimmed.split(".")
    if len(parts) != 3:
        return False
    payload_seg = parts[1]
    padded = payload_seg + "=" * (-len(payload_seg) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        claims = json.loads(decoded.decode("utf-8"))
    except Exception:
        return False
    if isinstance(claims, dict):
        role = claims.get("role")
        if isinstance(role, str) and role.strip().lower() == "service_role":
            return True
    return False


def _sanitize_public_supabase_url(raw_url: str) -> str:
    """Return only ``scheme://host[:port]``, stripping userinfo, path, query, and fragment."""
    trimmed = raw_url.strip()
    if not trimmed or any(ch in "\r\n\t" for ch in trimmed):
        return ""
    try:
        parsed = urlsplit(trimmed)
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname
        port = parsed.port
    except Exception:
        return ""
    if scheme not in ("http", "https") or not hostname or any(ch.isspace() for ch in hostname):
        return ""
    host = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None:
        return f"{scheme}://{host}:{port}"
    return f"{scheme}://{host}"


@router.get("/public-config")
@handle_api_exceptions("get dalton public config", logger)
async def get_public_config_endpoint(
    response: Response,
) -> dict[str, Any]:
    """Unauthenticated pre-login public configuration for the frontend SPA."""
    from src.config import settings as app_settings
    from src.dalton.profile import DeploymentProfile, resolve_profile
    from src.dalton.settings import (
        get_bot_name,
        get_brand_mark,
        get_brand_name,
        get_dalton_auth_mode,
        get_dalton_invite_email_domain,
        get_public_contact_emails,
        get_public_cookie_domain,
        get_public_privacy_url,
        get_supabase_publishable_key,
        get_supabase_url,
    )
    from src.dalton.user_locale import default_user_locale

    if not is_dalton_enabled():
        raise HTTPException(status_code=404, detail="Dalton mode disabled")
    response.headers["Cache-Control"] = "no-store"

    profile = resolve_profile()
    auth_mode = get_dalton_auth_mode()
    payload: dict[str, Any] = {
        "auth_mode": auth_mode,
        "profile": profile.value,
        "brand_name": get_brand_name(),
        "brand_mark": get_brand_mark(),
        # "" follows the brand name (the frontend resolves it, so a runtime rename carries over).
        "bot_name": get_bot_name(),
        "invite_email_domain": get_dalton_invite_email_domain(),
        # Language for an account that never picked one; "" follows the browser.
        "default_user_locale": default_user_locale(profile) or "",
        # Only Everflow starts the onboarding interview on its own; Core runs it on
        # the user's own keys, so it waits for a click (also the frontend default).
        "onboarding_auto_start": profile is DeploymentProfile.EVERFLOW,
        # Everflow members get setup models only from the curated list, so an
        # empty list leaves them none; Core members bring their own keys.
        "curated_empty_means_no_models": profile is DeploymentProfile.EVERFLOW,
        "cookie_domain": get_public_cookie_domain(),
        "contact_emails": get_public_contact_emails(),
        "privacy_url": get_public_privacy_url(),
    }
    if auth_mode == "supabase":
        # Publish the pair only when both halves are usable, so the browser
        # never mixes a runtime URL with a build-time key (or the reverse).
        sanitized_url = _sanitize_public_supabase_url(get_supabase_url())
        pub_key = get_supabase_publishable_key().strip()
        if _is_privileged_supabase_key(pub_key):
            logger.warning(
                "Refusing to expose privileged SUPABASE_PUBLISHABLE_KEY in /api/v1/dalton/public-config"
            )
        elif sanitized_url and pub_key:
            payload["supabase_url"] = sanitized_url
            payload["supabase_publishable_key"] = pub_key
    elif auth_mode == "oss":
        raw_auth_user = os.getenv("AUTH_USER_ID")
        if raw_auth_user is not None:
            auth_user_id = raw_auth_user.strip() or "local-dev-user"
        else:
            auth_user_id = (
                getattr(app_settings, "LOCAL_DEV_USER_ID", None) or ""
            ).strip() or "local-dev-user"
        payload["auth_user_id"] = auth_user_id
    return payload


@router.get("/capabilities")
@handle_api_exceptions("get dalton capabilities", logger)
async def get_capabilities_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    """Read-only deployment capability set and public brand metadata for the frontend."""
    _ = user_id
    _require_dalton_enabled()
    return get_capabilities_payload()


@router.get("/openclaw/health")
@handle_api_exceptions("probe openclaw health", logger)
async def get_openclaw_health_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_dalton_enabled()
    return await probe_health(user_id=user_id)


def _require_maintenance_service_token(request: Request) -> None:
    """Validate ``X-Service-Token`` for host-side maintenance gate probes (fail closed)."""
    from src.config import env as server_env
    from src.dalton.auth import is_dalton_service_request

    configured = (
        os.getenv("INTERNAL_SERVICE_TOKEN")
        or getattr(server_env, "INTERNAL_SERVICE_TOKEN", "")
        or ""
    ).strip()
    if not configured:
        raise HTTPException(
            status_code=503,
            detail={
                "ok": False,
                "status": "maintenance_probe_unconfigured",
                "error": "maintenance_probe_unconfigured",
                "error_code": "maintenance_probe_unconfigured",
                "message": "INTERNAL_SERVICE_TOKEN is not configured.",
            },
        )
    sent = request.headers.get("X-Service-Token", "")
    if not is_dalton_service_request(sent_token=sent, configured_token=configured):
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing X-Service-Token",
        )


@router.get("/maintenance/admission")
@handle_api_exceptions("get maintenance admission status", logger)
async def get_maintenance_admission_status_endpoint(
    request: Request,
) -> dict[str, Any]:
    """Read-only maintenance gate status for host ops verification (§6.4b (1) #2)."""
    _require_dalton_enabled()
    _require_maintenance_service_token(request)
    from src.dalton.maintenance_gate import (
        read_maintenance_state,
        resolve_maintenance_state_file,
    )

    state = read_maintenance_state()
    return {
        "ok": True,
        **state.to_dict(),
        "exists": state.exists,
        "state_file": str(resolve_maintenance_state_file()),
    }


@router.post("/maintenance/admission/probe")
@handle_api_exceptions("probe maintenance admission gate", logger)
async def probe_maintenance_admission_endpoint(
    request: Request,
    workspace_id: str | None = Query(default=None),
) -> dict[str, Any]:
    """Admission probe endpoint: returns 503 ``maintenance_in_progress`` when paused (§6.4b (1) #2)."""
    _require_dalton_enabled()
    _require_maintenance_service_token(request)
    from src.dalton.maintenance_gate import enforce_maintenance_admission

    target_ws = workspace_id
    if target_ws is None:
        try:
            body = await request.json()
            if isinstance(body, dict) and body.get("workspace_id"):
                target_ws = str(body["workspace_id"]).strip() or None
        except Exception:
            pass
    state = enforce_maintenance_admission(
        workspace_id=target_ws,
        context="maintenance_probe",
    )
    return {
        "ok": True,
        "admitted": True,
        **state.to_dict(),
    }


@router.get("/diagnostics/browser-memory")
@handle_api_exceptions("get browser memory diagnostics", logger)
async def get_browser_memory_diagnostics_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_pm_user(user_id)
    from src.observability.browser_memory import get_browser_memory_diagnostics

    return get_browser_memory_diagnostics()


# ---------------------------------------------------------------------------
# Native-subscription model sync (check → confirm → add-only runtime overlay)
# ---------------------------------------------------------------------------


@router.get(
    "/native-models/status",
    dependencies=[Depends(require_capability_dep(CapabilityId.NATIVE_OAUTH_SYNC))],
)
@handle_api_exceptions("get native models status", logger)
async def get_native_models_status_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    require_capability(CapabilityId.NATIVE_OAUTH_SYNC)
    return await get_native_status()


@router.post(
    "/native-models/check",
    dependencies=[Depends(require_capability_dep(CapabilityId.NATIVE_OAUTH_SYNC))],
)
@handle_api_exceptions("check native provider models", logger)
async def check_native_models_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    require_capability(CapabilityId.NATIVE_OAUTH_SYNC)
    _require_pm_user(user_id)
    return await run_native_check(user_id=user_id)


@router.post(
    "/native-models/sync",
    dependencies=[Depends(require_capability_dep(CapabilityId.NATIVE_OAUTH_SYNC))],
)
@handle_api_exceptions("sync native provider models", logger)
async def sync_native_models_endpoint(
    body: NativeModelSyncRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    require_capability(CapabilityId.NATIVE_OAUTH_SYNC)
    _require_pm_user(user_id)
    return await run_native_sync(user_id=user_id, model_keys=body.models)


@router.post(
    "/native-models/retire",
    dependencies=[Depends(require_capability_dep(CapabilityId.NATIVE_OAUTH_SYNC))],
)
@handle_api_exceptions("retire native provider models", logger)
async def retire_native_models_endpoint(
    body: NativeModelKeysRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    require_capability(CapabilityId.NATIVE_OAUTH_SYNC)
    _require_pm_user(user_id)
    return await run_native_retire(user_id=user_id, model_keys=body.keys)


@router.post(
    "/native-models/restore",
    dependencies=[Depends(require_capability_dep(CapabilityId.NATIVE_OAUTH_SYNC))],
)
@handle_api_exceptions("restore retired native models", logger)
async def restore_native_models_endpoint(
    body: NativeModelKeysRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    require_capability(CapabilityId.NATIVE_OAUTH_SYNC)
    _require_pm_user(user_id)
    return await run_native_restore(user_id=user_id, model_keys=body.keys)


# ---------------------------------------------------------------------------
# Team Model Catalog (d051): versioned DB catalog admin & rollback API
# ---------------------------------------------------------------------------


def _raise_catalog_http(exc: Exception) -> None:
    from pydantic import ValidationError as PydanticValidationError

    from src.dalton.services.team_model_catalog.constants import CatalogError

    if isinstance(exc, CatalogError):
        raise HTTPException(
            status_code=exc.status_code, detail=exc.to_http_detail()
        ) from exc
    if isinstance(exc, PydanticValidationError):
        raise HTTPException(
            status_code=422,
            detail=exc.errors(include_url=False, include_context=False, include_input=False),
        ) from exc
    raise exc


async def _require_catalog_admin(user_id: str) -> None:
    _require_dalton_enabled()
    from src.dalton.credentials import require_catalog_admin_async

    await require_catalog_admin_async(user_id)


def _stamp_catalog_revision_header(response: Response, payload: dict[str, Any]) -> dict[str, Any]:
    from src.dalton.services.team_model_catalog.constants import CATALOG_REVISION_HEADER

    rev = payload.get("revision")
    if rev is not None:
        response.headers[CATALOG_REVISION_HEADER] = str(rev)
    return payload


@router.get("/team-models")
@handle_api_exceptions("get team model catalog", logger)
async def get_team_models_catalog_endpoint(
    response: Response,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    await _require_catalog_admin(user_id)
    from src.dalton.services.team_model_catalog.service import get_team_catalog_overview

    try:
        return _stamp_catalog_revision_header(response, await get_team_catalog_overview())
    except Exception as exc:
        _raise_catalog_http(exc)
        raise


@router.post("/team-models")
@handle_api_exceptions("create team catalog model", logger)
async def create_team_model_endpoint(
    body: dict[str, Any],
    response: Response,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    await _require_catalog_admin(user_id)
    from src.dalton.services.team_model_catalog.service import create_catalog_model
    from src.dalton.services.team_model_catalog.validation import CatalogModelUpsertInput

    try:
        parsed = CatalogModelUpsertInput.model_validate(body)
        return _stamp_catalog_revision_header(
            response, await create_catalog_model(actor_user_id=user_id, data=parsed)
        )
    except Exception as exc:
        _raise_catalog_http(exc)
        raise


@router.post("/team-models/provider-variants")
@handle_api_exceptions("create team catalog provider variant", logger)
async def create_team_provider_variant_endpoint(
    body: dict[str, Any],
    response: Response,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    await _require_catalog_admin(user_id)
    from src.dalton.services.team_model_catalog.service import upsert_provider_variant
    from src.dalton.services.team_model_catalog.validation import ProviderVariantUpsertInput

    try:
        parsed = ProviderVariantUpsertInput.model_validate(body)
        return _stamp_catalog_revision_header(
            response,
            await upsert_provider_variant(actor_user_id=user_id, data=parsed, is_update=False),
        )
    except Exception as exc:
        _raise_catalog_http(exc)
        raise


@router.put("/team-models/provider-variants/{provider_slug}")
@handle_api_exceptions("update team catalog provider variant", logger)
async def update_team_provider_variant_endpoint(
    provider_slug: str,
    body: dict[str, Any],
    response: Response,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    await _require_catalog_admin(user_id)
    from src.dalton.services.team_model_catalog.service import upsert_provider_variant
    from src.dalton.services.team_model_catalog.validation import ProviderVariantUpsertInput

    try:
        merged = {**body, "provider_slug": provider_slug}
        parsed = ProviderVariantUpsertInput.model_validate(merged)
        return _stamp_catalog_revision_header(
            response,
            await upsert_provider_variant(actor_user_id=user_id, data=parsed, is_update=True),
        )
    except Exception as exc:
        _raise_catalog_http(exc)
        raise


@router.put("/team-models/curated")
@handle_api_exceptions("update team catalog curated setup", logger)
async def update_team_curated_setup_endpoint(
    body: dict[str, Any],
    response: Response,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    await _require_catalog_admin(user_id)
    from src.dalton.services.team_model_catalog.service import update_curated_setup
    from src.dalton.services.team_model_catalog.validation import CuratedSetupUpdateInput

    try:
        parsed = CuratedSetupUpdateInput.model_validate(body)
        return _stamp_catalog_revision_header(
            response, await update_curated_setup(actor_user_id=user_id, data=parsed)
        )
    except Exception as exc:
        _raise_catalog_http(exc)
        raise


@router.get("/team-models/revisions")
@handle_api_exceptions("list team model catalog revisions", logger)
async def list_team_model_revisions_endpoint(
    response: Response,
    user_id: CurrentUserId,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    await _require_catalog_admin(user_id)
    from src.dalton.services.team_model_catalog.service import list_revisions_view

    return _stamp_catalog_revision_header(
        response, await list_revisions_view(limit=limit, offset=offset)
    )


@router.get("/team-models/revisions/{revision}")
@handle_api_exceptions("get team model catalog revision", logger)
async def get_team_model_revision_endpoint(
    revision: int,
    response: Response,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    await _require_catalog_admin(user_id)
    from src.dalton.database.team_model_catalog import get_catalog_revision
    from src.dalton.services.team_model_catalog.compiled import confirmed_catalog
    from src.dalton.services.team_model_catalog.constants import CATALOG_REVISION_HEADER
    from src.dalton.services.team_model_catalog.service import (
        sanitize_revision_record_for_capabilities,
    )

    row = await get_catalog_revision(revision)
    if row is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "revision_not_found", "message": f"Revision {revision} not found."},
        )
    compiled = await confirmed_catalog()
    response.headers[CATALOG_REVISION_HEADER] = str(compiled.revision)
    sanitized_row = sanitize_revision_record_for_capabilities(
        row, oauth_sync_enabled=compiled.oauth_sync_enabled
    )
    return {"current_revision": compiled.revision, "revision_record": sanitized_row}


@router.post("/team-models/rollback")
@handle_api_exceptions("rollback team model catalog", logger)
async def rollback_team_models_endpoint(
    body: dict[str, Any],
    response: Response,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    await _require_catalog_admin(user_id)
    from src.dalton.services.team_model_catalog.service import rollback_catalog
    from src.dalton.services.team_model_catalog.validation import CatalogRollbackInput

    try:
        parsed = CatalogRollbackInput.model_validate(body)
        return _stamp_catalog_revision_header(
            response, await rollback_catalog(actor_user_id=user_id, data=parsed)
        )
    except Exception as exc:
        _raise_catalog_http(exc)
        raise


@router.post("/team-models/test-call")
@handle_api_exceptions("test call team catalog model", logger)
async def test_call_team_model_endpoint(
    body: dict[str, Any],
    user_id: CurrentUserId,
) -> dict[str, Any]:
    await _require_catalog_admin(user_id)
    from src.dalton.services.team_model_catalog.service import run_catalog_test_call
    from src.dalton.services.team_model_catalog.validation import CatalogTestCallInput

    try:
        parsed = CatalogTestCallInput.model_validate(body)
        return await run_catalog_test_call(actor_user_id=user_id, data=parsed)
    except Exception as exc:
        _raise_catalog_http(exc)
        raise


@router.post("/team-models/legacy-import/resolve")
@handle_api_exceptions("resolve legacy native overlay import", logger)
async def resolve_team_legacy_import_endpoint(
    body: dict[str, Any],
    response: Response,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    await _require_catalog_admin(user_id)
    from src.dalton.services.team_model_catalog.legacy_import import resolve_legacy_import
    from src.dalton.services.team_model_catalog.validation import LegacyImportResolveInput

    try:
        parsed = LegacyImportResolveInput.model_validate(body)
        return _stamp_catalog_revision_header(
            response,
            await resolve_legacy_import(
                actor_user_id=user_id,
                action=parsed.action,
                persist_known_retired=parsed.persist_known_retired,
                expected_revision=parsed.expected_revision,
                comment=parsed.comment,
            ),
        )
    except Exception as exc:
        _raise_catalog_http(exc)
        raise


@router.put("/team-models/{model_key}")
@handle_api_exceptions("update team catalog model", logger)
async def update_team_model_endpoint(
    model_key: str,
    body: dict[str, Any],
    response: Response,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    await _require_catalog_admin(user_id)
    from src.dalton.services.team_model_catalog.service import update_catalog_model
    from src.dalton.services.team_model_catalog.validation import CatalogModelUpsertInput

    try:
        parsed = CatalogModelUpsertInput.model_validate(body)
        return _stamp_catalog_revision_header(
            response,
            await update_catalog_model(actor_user_id=user_id, model_key=model_key, data=parsed),
        )
    except Exception as exc:
        _raise_catalog_http(exc)
        raise


@router.post("/team-models/{model_key}/visibility")
@handle_api_exceptions("set team catalog model visibility", logger)
async def set_team_model_visibility_endpoint(
    model_key: str,
    body: dict[str, Any],
    response: Response,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    await _require_catalog_admin(user_id)
    from src.dalton.services.team_model_catalog.service import set_catalog_model_visibility
    from src.dalton.services.team_model_catalog.validation import ModelVisibilityInput

    try:
        parsed = ModelVisibilityInput.model_validate(body)
        return _stamp_catalog_revision_header(
            response,
            await set_catalog_model_visibility(
                actor_user_id=user_id, model_key=model_key, data=parsed
            ),
        )
    except Exception as exc:
        _raise_catalog_http(exc)
        raise


@router.post("/team-models/{model_key}/retire")
@handle_api_exceptions("retire team catalog model", logger)
async def retire_team_model_endpoint(
    model_key: str,
    body: dict[str, Any],
    response: Response,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    await _require_catalog_admin(user_id)
    from src.dalton.services.team_model_catalog.service import retire_catalog_model
    from src.dalton.services.team_model_catalog.validation import ModelRetireInput

    try:
        parsed = ModelRetireInput.model_validate(body)
        return _stamp_catalog_revision_header(
            response,
            await retire_catalog_model(actor_user_id=user_id, model_key=model_key, data=parsed),
        )
    except Exception as exc:
        _raise_catalog_http(exc)
        raise


@router.post("/team-models/{model_key}/restore")
@handle_api_exceptions("restore team catalog model", logger)
async def restore_team_model_endpoint(
    model_key: str,
    body: dict[str, Any],
    response: Response,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    await _require_catalog_admin(user_id)
    from src.dalton.services.team_model_catalog.service import restore_catalog_model
    from src.dalton.services.team_model_catalog.validation import ModelRestoreInput

    try:
        parsed = ModelRestoreInput.model_validate(body)
        return _stamp_catalog_revision_header(
            response,
            await restore_catalog_model(actor_user_id=user_id, model_key=model_key, data=parsed),
        )
    except Exception as exc:
        _raise_catalog_http(exc)
        raise


@router.post("/team-models/{model_key}/restore-default")
@handle_api_exceptions("restore team catalog model factory default", logger)
async def restore_team_model_default_endpoint(
    model_key: str,
    response: Response,
    user_id: CurrentUserId,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    await _require_catalog_admin(user_id)
    from src.dalton.services.team_model_catalog.service import restore_factory_default_model
    from src.dalton.services.team_model_catalog.validation import ModelRestoreInput

    try:
        parsed = ModelRestoreInput.model_validate(body or {})
        return _stamp_catalog_revision_header(
            response,
            await restore_factory_default_model(
                actor_user_id=user_id,
                model_key=model_key,
                expected_revision=parsed.expected_revision,
                comment=parsed.comment,
            ),
        )
    except Exception as exc:
        _raise_catalog_http(exc)
        raise


# ---------------------------------------------------------------------------
# P0N.8: Native Model Provider Status, Probe & Available Models
# ---------------------------------------------------------------------------


@router.get("/providers/status")
@handle_api_exceptions("get dalton providers status", logger)
async def get_providers_status_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_dalton_enabled()
    return await get_providers_status(user_id=user_id)


@router.post("/providers/{provider}/probe")
@handle_api_exceptions("probe dalton provider", logger)
async def probe_provider_endpoint(
    provider: str,
    user_id: CurrentUserId,
    body: ProviderProbeRequest | None = None,
) -> dict[str, Any]:
    _require_dalton_enabled()
    return await probe_provider(
        user_id=user_id,
        provider=provider,
        model_key=body.model_key if body else None,
    )


@router.get("/providers/available-models")
@handle_api_exceptions("get dalton available models", logger)
async def get_available_models_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_dalton_enabled()
    return await get_available_models_report(user_id=user_id)


# ---------------------------------------------------------------------------
# P0.8: Local Daily USD Budget & Task Caps
# ---------------------------------------------------------------------------


@router.get("/budget")
@handle_api_exceptions("get dalton budget settings", logger)
async def get_budget_endpoint(user_id: CurrentUserId) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.access_tiers import is_admin_user
    from src.dalton.settings import is_dalton_auth_enabled

    caller_is_admin = (
        await is_admin_user(user_id) if is_dalton_auth_enabled() else True
    )
    return await get_budget_settings(user_id, include_company=caller_is_admin)


_budget_optional_bearer = HTTPBearer(auto_error=False)


@router.put("/budget")
@handle_api_exceptions("update dalton budget settings", logger)
async def update_budget_endpoint(
    body: BudgetSettingsUpdateRequest,
    user_id: CurrentUserId,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_budget_optional_bearer),
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.access_tiers import is_admin_user
    from src.dalton.database.budget import _UNSET
    from src.dalton.settings import is_dalton_auth_enabled, is_dalton_single_user_oss_mode

    caller_is_admin = (
        await is_admin_user(user_id) if is_dalton_auth_enabled() else True
    )
    fields_set = body.model_fields_set
    ucash_arg: Any = (
        body.unattended_cash_daily_cap_usd
        if "unattended_cash_daily_cap_usd" in fields_set
        else _UNSET
    )
    # Team fields are written only from an administrator's web session, checked
    # live (not the cached role); service and CLI callers are refused. In the
    # single-user loopback mode the local owner's own requests write them.
    if fields_set & {"company_unattended_cash_daily_cap_usd", "new_member_daily_cap_usd"}:
        if is_dalton_single_user_oss_mode():
            refuse_non_web_session(request, credentials)
        else:
            await require_deployment_admin_session(request, credentials)
    company_ucash_arg: Any = (
        body.company_unattended_cash_daily_cap_usd
        if "company_unattended_cash_daily_cap_usd" in fields_set
        else _UNSET
    )
    new_member_cap_arg: Any = (
        body.new_member_daily_cap_usd
        if "new_member_daily_cap_usd" in fields_set
        else _UNSET
    )

    try:
        return await save_budget_settings(
            user_id,
            daily_cap_usd=(
                body.daily_cap_usd
                if "daily_cap_usd" in fields_set and body.daily_cap_usd is not None
                else _UNSET
            ),
            default_task_cap_usd=(
                body.default_task_cap_usd
                if "default_task_cap_usd" in fields_set
                else _UNSET
            ),
            unattended_cash_daily_cap_usd=ucash_arg,
            company_unattended_cash_daily_cap_usd=company_ucash_arg,
            new_member_daily_cap_usd=new_member_cap_arg,
            include_company=caller_is_admin,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/budget/task-caps/{scope_kind}/{scope_id}")
@handle_api_exceptions("upsert dalton task cap", logger)
async def upsert_task_cap_endpoint(
    scope_kind: str,
    scope_id: str,
    body: TaskCapUpdateRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_dalton_enabled()
    try:
        return await put_scoped_task_cap(user_id, scope_kind, scope_id, body.cap_usd)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/budget/task-caps/{scope_kind}/{scope_id}")
@handle_api_exceptions("delete dalton task cap", logger)
async def delete_task_cap_endpoint(
    scope_kind: str,
    scope_id: str,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_dalton_enabled()
    deleted = await remove_scoped_task_cap(user_id, scope_kind, scope_id)
    return {"deleted": deleted}


@router.get("/budget/today")
@handle_api_exceptions("get dalton budget today", logger)
async def get_budget_today_endpoint(user_id: CurrentUserId) -> dict[str, Any]:
    _require_dalton_enabled()
    return await get_budget_today(user_id=user_id)


# ---------------------------------------------------------------------------
# PK.7 & PK.13: Knowledge Versions, Verdicts, Publications, Board & Autonomy
# ---------------------------------------------------------------------------


@router.get("/workspaces/team")
@handle_api_exceptions("list team workspaces", logger)
async def list_team_workspaces_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    if not is_dalton_enabled():
        raise HTTPException(status_code=404, detail="Dalton mode disabled")
    from src.dalton.access_tiers import get_user_tier
    from src.dalton.settings import (
        is_colleague_dispatch_enabled,
        is_dalton_auth_enabled,
    )

    if not has_capability(CapabilityId.COLLEAGUE_SHARING):
        uid = str(user_id or "").strip()
        if not uid:
            raise HTTPException(status_code=401, detail="Authentication required")
        caller_tier = (
            await get_user_tier(uid)
            if is_dalton_auth_enabled()
            else "internal"
        )
        return {
            "members": [],
            "caller_tier": caller_tier,
            "colleague_dispatch_enabled": False,
        }

    from src.dalton.sharing import list_team_workspaces

    members = await list_team_workspaces(user_id)
    # The sidebar hides the whole "团队" section for external members.
    caller_tier = await get_user_tier(user_id)
    return {
        "members": members,
        "caller_tier": caller_tier,
        "colleague_dispatch_enabled": is_colleague_dispatch_enabled(),
    }


@router.get("/workspaces/{workspace_id}/sharing")
@handle_api_exceptions("get workspace sharing settings", logger)
async def get_workspace_sharing_endpoint(
    workspace_id: str,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    if not is_dalton_enabled():
        raise HTTPException(status_code=404, detail="Dalton mode disabled")
    from src.server.database.home_workspace import is_home_stand_in_row, is_reserved_row
    from src.dalton.access_tiers import classify_owner_tier, get_user_tier, is_admin_user
    from src.dalton.settings import (
        is_colleague_dispatch_enabled,
        is_dalton_auth_enabled,
    )
    from src.dalton.sharing import (
        can_edit_workspace_sharing,
        get_workspace_sharing,
        is_former_home_row,
        require_team_reader,
        require_workspace_access,
    )
    from src.server.database import workspace as ws_db

    uid = str(user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")

    is_pm = await is_admin_user(uid, include_config_defaults=True)
    if is_dalton_auth_enabled() and not is_pm:
        await require_team_reader(uid)

    ws = await ws_db.get_workspace(workspace_id)
    if ws is None or ws.get("status") == "deleted":
        raise HTTPException(status_code=404, detail="Workspace not found")

    owner_id = str(ws.get("user_id") or "").strip()
    if is_home_stand_in_row(ws) and owner_id != uid:
        raise HTTPException(status_code=404, detail="Workspace not found")
    is_home = is_reserved_row(ws) or bool(ws.get("is_home")) or is_former_home_row(ws)

    if not has_capability(CapabilityId.COLLEAGUE_SHARING):
        if owner_id != uid:
            raise HTTPException(status_code=404, detail="Workspace not found")
        return {
            "workspace_id": str(ws["workspace_id"]),
            "cos_access": "hidden",
            "web_access": "hidden",
            "is_home": is_home,
            "can_edit": False,
            "owner_external": False,
            "colleague_dispatch_enabled": False,
            "updated_by": None,
            "updated_at": None,
        }

    # Classify the owner exactly once per request, before the Home branch and
    # any can_edit decision, so isolation and the owner_external flag can
    # never disagree: external callers and non-admins on external-owned (or
    # unresolvable) workspaces get 404; an external-owned Home is 404 even
    # for admins (never shown to anyone but its owner).
    owner_tier: str | None = None
    if is_dalton_auth_enabled() and owner_id and owner_id != uid:
        caller_tier = await get_user_tier(uid)
        if caller_tier == "external":
            raise HTTPException(status_code=404, detail="Workspace not found")
        owner_tier = await classify_owner_tier(owner_id)
        if owner_tier == "unknown":
            raise HTTPException(status_code=404, detail="Workspace not found")
        if owner_tier == "external" and is_home:
            raise HTTPException(status_code=404, detail="Workspace not found")

    if is_home:
        if owner_id != uid:
            raise HTTPException(
                status_code=403,
                detail="Home workspace is not shared with team members",
            )
        return {
            "workspace_id": str(ws["workspace_id"]),
            "cos_access": "hidden",
            "web_access": "hidden",
            "is_home": True,
            "can_edit": False,
            "can_edit_web_access": False,
            "can_edit_cos_access": False,
            "can_edit_team_memory": False,
            "colleague_dispatch_enabled": is_colleague_dispatch_enabled(),
            "updated_by": None,
            "updated_at": None,
        }

    effective_owner_tier = owner_tier
    if (
        effective_owner_tier is None
        and is_dalton_auth_enabled()
        and owner_id
    ):
        effective_owner_tier = await classify_owner_tier(owner_id)

    if is_dalton_auth_enabled() and effective_owner_tier == "unknown":
        if owner_id != uid:
            raise HTTPException(status_code=404, detail="Workspace not found")
        sharing = await get_workspace_sharing(str(ws["workspace_id"]))
        return {
            **sharing,
            "cos_access": "hidden",
            "is_home": False,
            "can_edit": False,
            "can_edit_web_access": False,
            "can_edit_cos_access": False,
            "can_edit_team_memory": False,
            "owner_external": False,
            "colleague_dispatch_enabled": is_colleague_dispatch_enabled(),
        }

    owner_external = effective_owner_tier == "external"

    if owner_external:
        if owner_id != uid:
            if ws.get("status") in ("unbound", "deleted"):
                raise HTTPException(status_code=404, detail="Workspace not found")
            await require_team_reader(owner_id)
            sharing = await get_workspace_sharing(str(ws["workspace_id"]))
            if sharing.get("web_access") == "hidden":
                raise HTTPException(status_code=404, detail="Workspace not found")
            return {
                **sharing,
                "cos_access": "hidden",
                "is_home": False,
                "can_edit": False,
                "can_edit_web_access": False,
                "can_edit_cos_access": False,
                "can_edit_team_memory": False,
                "owner_external": True,
                "colleague_dispatch_enabled": is_colleague_dispatch_enabled(),
            }
        sharing = await get_workspace_sharing(str(ws["workspace_id"]))
        return {
            **sharing,
            "cos_access": "hidden",
            "is_home": False,
            "can_edit": True,
            "can_edit_web_access": True,
            "can_edit_cos_access": False,
            "can_edit_team_memory": False,
            "owner_external": True,
            "colleague_dispatch_enabled": is_colleague_dispatch_enabled(),
        }

    can_edit = can_edit_workspace_sharing(ws, uid)
    if not can_edit:
        if is_dalton_auth_enabled():
            await require_workspace_access(
                ws,
                uid,
                channel="web",
                need="read",
                workspace=ws,
            )
        else:
            raise HTTPException(
                status_code=403,
                detail="Not authorized to access this workspace",
            )

    sharing = await get_workspace_sharing(str(ws["workspace_id"]))
    return {
        **sharing,
        "is_home": False,
        "can_edit": can_edit,
        "can_edit_web_access": can_edit,
        "can_edit_cos_access": can_edit,
        "can_edit_team_memory": can_edit,
        "owner_external": False,
        "colleague_dispatch_enabled": is_colleague_dispatch_enabled(),
    }


@router.put(
    "/workspaces/{workspace_id}/sharing",
    dependencies=[Depends(require_capability_dep(CapabilityId.COLLEAGUE_SHARING))],
)
@handle_api_exceptions("update workspace sharing settings", logger)
async def update_workspace_sharing_endpoint(
    workspace_id: str,
    body: WorkspaceSharingUpdateRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    require_capability(CapabilityId.COLLEAGUE_SHARING)
    from src.dalton.access_tiers import is_admin_user
    from src.dalton.auth_guards import raise_external_member_forbidden
    from src.dalton.settings import (
        is_colleague_dispatch_enabled,
        is_dalton_auth_enabled,
    )
    from src.dalton.sharing import (
        VALID_ACCESS_LEVELS,
        can_edit_workspace_sharing,
        get_workspace_sharing,
        is_former_home_row,
        require_team_reader,
        upsert_workspace_sharing,
    )
    from src.server.database import workspace as ws_db
    from src.server.database.home_workspace import is_home_stand_in_row, is_reserved_row

    uid = str(user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")

    is_pm = await is_admin_user(uid, include_config_defaults=True)
    if is_dalton_auth_enabled() and not is_pm:
        await require_team_reader(uid)

    ws = await ws_db.get_workspace(workspace_id)
    if ws is None or ws.get("status") == "deleted":
        raise HTTPException(status_code=404, detail="Workspace not found")

    owner_id = str(ws.get("user_id") or "").strip()
    if is_home_stand_in_row(ws) and owner_id != uid:
        raise HTTPException(status_code=404, detail="Workspace not found")
    is_home = is_reserved_row(ws) or bool(ws.get("is_home")) or is_former_home_row(ws)

    # Classify the owner exactly once per request and reuse the result below:
    # a non-owner external caller always gets 404 (Home included); internal
    # callers get 404 for external-owned and unresolvable workspaces; an
    # external-owned Home is 404 even for admins (never shown to anyone).
    owner_tier: str | None = None
    if is_dalton_auth_enabled() and owner_id and owner_id != uid:
        from src.dalton.access_tiers import classify_owner_tier, get_user_tier

        caller_tier = await get_user_tier(uid)
        if caller_tier == "external":
            raise HTTPException(status_code=404, detail="Workspace not found")
        owner_tier = await classify_owner_tier(owner_id)
        if owner_tier == "unknown":
            raise HTTPException(status_code=404, detail="Workspace not found")
        if owner_tier == "external" and is_home:
            raise HTTPException(status_code=404, detail="Workspace not found")

    if is_home:
        if owner_id != uid and not is_pm:
            raise HTTPException(
                status_code=403,
                detail="Home workspace is not shared with team members",
            )
        raise HTTPException(
            status_code=400,
            detail="Home workspace cannot be shared",
        )

    effective_owner_tier = owner_tier
    if (
        effective_owner_tier is None
        and is_dalton_auth_enabled()
        and owner_id
    ):
        from src.dalton.access_tiers import classify_owner_tier

        effective_owner_tier = await classify_owner_tier(owner_id)

    if is_dalton_auth_enabled() and effective_owner_tier == "unknown":
        if owner_id != uid:
            raise HTTPException(status_code=404, detail="Workspace not found")
        raise_external_member_forbidden("无法确认成员等级，暂不可修改工作区共享设置")

    owner_external = effective_owner_tier == "external"
    if owner_external:
        if owner_id != uid:
            if ws.get("status") in ("unbound", "deleted"):
                raise HTTPException(status_code=404, detail="Workspace not found")
            await require_team_reader(owner_id)
            sharing = await get_workspace_sharing(str(ws["workspace_id"]))
            if sharing.get("web_access") == "hidden":
                raise HTTPException(status_code=404, detail="Workspace not found")
            raise HTTPException(
                status_code=403,
                detail="Only workspace owner may modify sharing settings",
            )
        if body.cos_access is not None:
            raise_external_member_forbidden("外部成员不能开启或修改研究总监访问权限")

    if not can_edit_workspace_sharing(ws, uid):
        raise HTTPException(
            status_code=403,
            detail="Only workspace owner or PM may modify sharing settings",
        )

    if body.cos_access is None and body.web_access is None:
        raise HTTPException(
            status_code=400,
            detail="At least one of cos_access or web_access must be provided",
        )

    cos_val: str | None = None
    if body.cos_access is not None:
        cos_val = str(body.cos_access).strip().lower()
        if cos_val not in VALID_ACCESS_LEVELS:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid cos_access: {body.cos_access!r}",
            )

    web_val: str | None = None
    if body.web_access is not None:
        web_val = str(body.web_access).strip().lower()
        if web_val not in VALID_ACCESS_LEVELS:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid web_access: {body.web_access!r}",
            )

    saved = await upsert_workspace_sharing(
        str(ws["workspace_id"]),
        cos_access="hidden" if owner_external else cos_val,
        web_access=web_val,
        updated_by=uid,
    )
    return {
        **saved,
        **({"cos_access": "hidden"} if owner_external else {}),
        "is_home": False,
        "can_edit": True,
        "can_edit_web_access": True,
        "can_edit_cos_access": not owner_external,
        "can_edit_team_memory": not owner_external,
        "owner_external": owner_external,
        "colleague_dispatch_enabled": is_colleague_dispatch_enabled(),
    }


@router.get("/workspaces/{workspace_id}/settings")
@handle_api_exceptions("get workspace settings", logger)
async def get_workspace_settings_endpoint(
    workspace_id: str,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    from src.dalton.access_tiers import classify_owner_tier, get_user_tier, is_admin_user
    from src.dalton.settings import is_dalton_auth_enabled
    from src.dalton.sharing import (
        can_edit_workspace_settings,
        can_edit_workspace_sharing,
        get_workspace_settings,
        get_workspace_sharing,
        require_team_reader,
        require_workspace_access,
    )
    from src.server.database import workspace as ws_db
    from src.server.database.home_workspace import is_home_stand_in_row, is_reserved_row

    uid = str(user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")

    is_pm = await is_admin_user(uid, include_config_defaults=True)
    if is_dalton_auth_enabled() and not is_pm:
        await require_team_reader(uid)

    ws = await ws_db.get_workspace(workspace_id)
    if ws is None or ws.get("status") == "deleted":
        raise HTTPException(status_code=404, detail="Workspace not found")

    owner_id = str(ws.get("user_id") or "").strip()
    if is_home_stand_in_row(ws) and owner_id != uid:
        raise HTTPException(status_code=404, detail="Workspace not found")
    is_home = is_reserved_row(ws) or bool(ws.get("is_home"))

    owner_tier: str | None = None
    if is_dalton_auth_enabled() and owner_id and owner_id != uid:
        caller_tier = await get_user_tier(uid)
        if caller_tier == "external":
            raise HTTPException(status_code=404, detail="Workspace not found")
        owner_tier = await classify_owner_tier(owner_id)
        if owner_tier == "unknown":
            raise HTTPException(status_code=404, detail="Workspace not found")
        if owner_tier == "external" and is_home:
            raise HTTPException(status_code=404, detail="Workspace not found")

    if is_home:
        if owner_id != uid:
            raise HTTPException(
                status_code=403,
                detail="Home workspace is not shared with team members",
            )
        return {
            "workspace_id": str(ws["workspace_id"]),
            "team_memory_enabled": False,
            "is_home": True,
            "can_edit": False,
            "can_edit_web_access": False,
            "can_edit_cos_access": False,
            "can_edit_team_memory": False,
            "owner_external": False,
            "updated_by": None,
            "updated_at": None,
        }

    effective_owner_tier = owner_tier
    if (
        effective_owner_tier is None
        and is_dalton_auth_enabled()
        and owner_id
    ):
        effective_owner_tier = await classify_owner_tier(owner_id)

    if is_dalton_auth_enabled() and effective_owner_tier == "unknown":
        if owner_id != uid:
            raise HTTPException(status_code=404, detail="Workspace not found")
        return {
            "workspace_id": str(ws["workspace_id"]),
            "team_memory_enabled": False,
            "is_home": False,
            "can_edit": False,
            "can_edit_web_access": False,
            "can_edit_cos_access": False,
            "can_edit_team_memory": False,
            "owner_external": False,
            "updated_by": None,
            "updated_at": None,
        }

    owner_external = effective_owner_tier == "external"

    if owner_external:
        if owner_id != uid:
            if not has_capability(CapabilityId.COLLEAGUE_SHARING):
                raise HTTPException(status_code=404, detail="Workspace not found")
            if ws.get("status") in ("unbound", "deleted"):
                raise HTTPException(status_code=404, detail="Workspace not found")
            await require_team_reader(owner_id)
            sharing = await get_workspace_sharing(str(ws["workspace_id"]))
            if sharing.get("web_access") == "hidden":
                raise HTTPException(status_code=404, detail="Workspace not found")
        is_owner = owner_id == uid
        return {
            "workspace_id": str(ws["workspace_id"]),
            "team_memory_enabled": False,
            "is_home": False,
            "can_edit": False,
            "can_edit_web_access": is_owner,
            "can_edit_cos_access": False,
            "can_edit_team_memory": False,
            "owner_external": True,
            "updated_by": None,
            "updated_at": None,
        }

    can_edit = can_edit_workspace_settings(ws, uid, owner_external=owner_external)
    can_edit_sh = can_edit_workspace_sharing(ws, uid)
    if not can_edit:
        if is_dalton_auth_enabled():
            await require_workspace_access(
                ws,
                uid,
                channel="web",
                need="read",
                workspace=ws,
            )
        else:
            raise HTTPException(
                status_code=403,
                detail="Not authorized to access this workspace",
            )

    settings_row = await get_workspace_settings(str(ws["workspace_id"]))
    return {
        **settings_row,
        "is_home": False,
        "can_edit": can_edit,
        "can_edit_web_access": can_edit_sh,
        "can_edit_cos_access": can_edit_sh,
        "can_edit_team_memory": can_edit,
        "owner_external": False,
    }


@router.put("/workspaces/{workspace_id}/settings")
@handle_api_exceptions("update workspace settings", logger)
async def update_workspace_settings_endpoint(
    workspace_id: str,
    body: WorkspaceSettingsUpdateRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    from src.dalton.access_tiers import classify_owner_tier, get_user_tier, is_admin_user
    from src.dalton.auth_guards import raise_external_member_forbidden
    from src.dalton.settings import is_dalton_auth_enabled
    from src.dalton.sharing import (
        can_edit_workspace_settings,
        get_workspace_sharing,
        require_team_reader,
        upsert_workspace_settings,
    )
    from src.server.database import workspace as ws_db
    from src.server.database.home_workspace import is_home_stand_in_row, is_reserved_row

    uid = str(user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")

    is_pm = await is_admin_user(uid, include_config_defaults=True)
    if is_dalton_auth_enabled() and not is_pm:
        await require_team_reader(uid)

    ws = await ws_db.get_workspace(workspace_id)
    if ws is None or ws.get("status") == "deleted":
        raise HTTPException(status_code=404, detail="Workspace not found")

    owner_id = str(ws.get("user_id") or "").strip()
    if is_home_stand_in_row(ws) and owner_id != uid:
        raise HTTPException(status_code=404, detail="Workspace not found")
    is_home = is_reserved_row(ws) or bool(ws.get("is_home"))

    owner_tier: str | None = None
    if is_dalton_auth_enabled() and owner_id and owner_id != uid:
        caller_tier = await get_user_tier(uid)
        if caller_tier == "external":
            raise HTTPException(status_code=404, detail="Workspace not found")
        owner_tier = await classify_owner_tier(owner_id)
        if owner_tier == "unknown":
            raise HTTPException(status_code=404, detail="Workspace not found")
        if owner_tier == "external" and is_home:
            raise HTTPException(status_code=404, detail="Workspace not found")

    if is_home:
        if owner_id != uid:
            raise HTTPException(
                status_code=403,
                detail="Home workspace is not shared with team members",
            )
        raise HTTPException(
            status_code=400,
            detail="Home workspace settings must be configured in user settings",
        )

    effective_owner_tier = owner_tier
    if (
        effective_owner_tier is None
        and is_dalton_auth_enabled()
        and owner_id
    ):
        effective_owner_tier = await classify_owner_tier(owner_id)

    if is_dalton_auth_enabled() and effective_owner_tier == "unknown":
        if owner_id != uid:
            raise HTTPException(status_code=404, detail="Workspace not found")
        raise_external_member_forbidden("无法确认成员等级，暂不可修改工作区设置")

    owner_external = effective_owner_tier == "external"
    if owner_external:
        if owner_id != uid:
            if not has_capability(CapabilityId.COLLEAGUE_SHARING):
                raise HTTPException(status_code=404, detail="Workspace not found")
            if ws.get("status") in ("unbound", "deleted"):
                raise HTTPException(status_code=404, detail="Workspace not found")
            await require_team_reader(owner_id)
            sharing = await get_workspace_sharing(str(ws["workspace_id"]))
            if sharing.get("web_access") == "hidden":
                raise HTTPException(status_code=404, detail="Workspace not found")
        raise_external_member_forbidden(
            "Only internal workspace owner may modify workspace settings"
        )

    if not can_edit_workspace_settings(ws, uid, owner_external=owner_external):
        raise HTTPException(
            status_code=403,
            detail="Only workspace owner may modify workspace settings",
        )

    saved = await upsert_workspace_settings(
        str(ws["workspace_id"]),
        team_memory_enabled=body.team_memory_enabled,
        updated_by=uid,
    )
    return {
        **saved,
        "is_home": False,
        "can_edit": True,
        "can_edit_web_access": True,
        "can_edit_cos_access": True,
        "can_edit_team_memory": True,
        "owner_external": False,
    }


@router.get("/sharing/user-settings")
@handle_api_exceptions("get user cos sharing settings", logger)
async def get_user_sharing_settings_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    if not is_dalton_enabled():
        raise HTTPException(status_code=404, detail="Dalton mode disabled")
    from src.dalton.access_tiers import get_user_tier
    from src.dalton.settings import (
        is_colleague_dispatch_enabled,
        is_dalton_auth_enabled,
    )
    from src.dalton.sharing import get_user_cos_sharing, require_team_reader

    uid = str(user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")

    if not has_capability(CapabilityId.COLLEAGUE_SHARING):
        if is_dalton_auth_enabled():
            await require_team_reader(uid)
            caller_tier = await get_user_tier(uid)
        else:
            caller_tier = "internal"
        return {
            "user_id": uid,
            "cos_rw_enabled": False,
            "cos_access": "hidden",
            "can_edit": False,
            "caller_tier": caller_tier,
            "colleague_dispatch_enabled": False,
            "updated_at": None,
        }

    if is_dalton_auth_enabled():
        await require_team_reader(uid)
        caller_tier = await get_user_tier(uid)
        if caller_tier == "external":
            return {
                "user_id": uid,
                "cos_rw_enabled": False,
                "cos_access": "hidden",
                "can_edit": False,
                "caller_tier": caller_tier,
                "colleague_dispatch_enabled": is_colleague_dispatch_enabled(),
                "updated_at": None,
            }
    else:
        caller_tier = "internal"

    settings_row = await get_user_cos_sharing(uid)
    return {
        **settings_row,
        "can_edit": True,
        "caller_tier": caller_tier,
        "colleague_dispatch_enabled": is_colleague_dispatch_enabled(),
    }


@router.put(
    "/sharing/user-settings",
    dependencies=[Depends(require_capability_dep(CapabilityId.COLLEAGUE_SHARING))],
)
@handle_api_exceptions("update user cos sharing settings", logger)
async def update_user_sharing_settings_endpoint(
    body: UserSharingUpdateRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    require_capability(CapabilityId.COLLEAGUE_SHARING)
    from src.dalton.access_tiers import get_user_tier
    from src.dalton.auth_guards import raise_external_member_forbidden
    from src.dalton.settings import (
        is_colleague_dispatch_enabled,
        is_dalton_auth_enabled,
    )
    from src.dalton.sharing import require_team_reader, upsert_user_cos_sharing

    uid = str(user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")

    if is_dalton_auth_enabled():
        await require_team_reader(uid)
        caller_tier = await get_user_tier(uid)
        if caller_tier == "external":
            raise_external_member_forbidden(
                "外部成员的工作区不对其他人的研究总监开放，无需此项设置"
            )
    else:
        caller_tier = "internal"

    saved = await upsert_user_cos_sharing(
        uid, cos_rw_enabled=body.cos_rw_enabled
    )
    return {
        **saved,
        "can_edit": True,
        "caller_tier": caller_tier,
        "colleague_dispatch_enabled": is_colleague_dispatch_enabled(),
    }


@router.get(
    "/user-settings",
    dependencies=[Depends(require_capability_dep(CapabilityId.CONVERSATION_ARCHIVE))],
)
@handle_api_exceptions("get user team memory settings", logger)
async def get_user_settings_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    require_capability(CapabilityId.CONVERSATION_ARCHIVE)
    from src.dalton.access_tiers import get_user_tier
    from src.dalton.settings import is_dalton_auth_enabled
    from src.dalton.sharing import (
        get_user_team_memory_settings,
        require_team_reader,
    )

    uid = str(user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")

    if is_dalton_auth_enabled():
        await require_team_reader(uid)
        caller_tier = await get_user_tier(uid)
        if caller_tier == "external":
            return {
                "user_id": uid,
                "home_team_memory_enabled": False,
                "can_edit": False,
                "caller_tier": caller_tier,
                "updated_at": None,
            }
    else:
        caller_tier = "internal"

    settings_row = await get_user_team_memory_settings(uid)
    return {
        **settings_row,
        "can_edit": True,
        "caller_tier": caller_tier,
    }


@router.put(
    "/user-settings",
    dependencies=[Depends(require_capability_dep(CapabilityId.CONVERSATION_ARCHIVE))],
)
@handle_api_exceptions("update user team memory settings", logger)
async def update_user_settings_endpoint(
    body: UserSettingsUpdateRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    require_capability(CapabilityId.CONVERSATION_ARCHIVE)
    from src.dalton.access_tiers import get_user_tier
    from src.dalton.auth_guards import raise_external_member_forbidden
    from src.dalton.settings import is_dalton_auth_enabled
    from src.dalton.sharing import (
        require_team_reader,
        upsert_user_team_memory_settings,
    )

    uid = str(user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")

    if is_dalton_auth_enabled():
        await require_team_reader(uid)
        caller_tier = await get_user_tier(uid)
        if caller_tier == "external":
            raise_external_member_forbidden("外部成员不提供团队记忆设置")
    else:
        caller_tier = "internal"

    saved = await upsert_user_team_memory_settings(
        uid, home_team_memory_enabled=body.home_team_memory_enabled
    )
    return {
        **saved,
        "can_edit": True,
        "caller_tier": caller_tier,
    }


@router.get("/credentials/status")
@handle_api_exceptions("get team credentials status", logger)
async def get_team_credentials_status_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    """Return team credential sharing status and caller disconnect permission (`DALTON-HOOK(team-credentials)`)."""
    from src.dalton.credentials import (
        credential_user_id,
        get_team_credential_holder_id,
        is_credential_admin,
        is_team_credential_sharing_enabled,
    )
    from src.dalton.invites import get_user_tier
    from src.dalton.settings import (
        get_dalton_auth_mode,
        get_dalton_config,
        is_dalton_sharing_auth_enabled,
        is_dalton_single_user_oss_mode,
    )

    cfg = get_dalton_config()
    enabled = is_team_credential_sharing_enabled()
    can_disconnect = is_credential_admin(user_id)
    auth_mode = get_dalton_auth_mode()
    if is_dalton_single_user_oss_mode():
        caller_tier = "admin"
        can_invite = False
    else:
        caller_tier = await get_user_tier(user_id)
        can_invite = caller_tier in ("admin", "internal")
    return {
        "sharing": cfg.credentials.sharing,
        "enabled": enabled,
        "holder_user_id": get_team_credential_holder_id(),
        "credential_user_id": credential_user_id(user_id),
        "is_pm": can_disconnect,
        "can_disconnect": can_disconnect,
        "can_invite": can_invite,
        "caller_tier": caller_tier,
        "auth_mode": auth_mode,
        "colleague_sharing_enabled": is_dalton_sharing_auth_enabled(),
    }


@router.get("/knowledge/{workspace_id}/{doc}/versions")
@handle_api_exceptions("list knowledge versions", logger)
async def list_knowledge_versions_endpoint(
    workspace_id: str,
    doc: str,
    user_id: CurrentUserId,
    limit: int = Query(default=50, ge=1, le=200),
    before: int | None = Query(default=None),
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.database import knowledge as db_knowledge
    from src.dalton.settings import is_dalton_supabase_auth_enabled
    from src.dalton.sharing import require_workspace_reader

    if is_dalton_supabase_auth_enabled():
        await require_workspace_reader(workspace_id, user_id)
    else:
        await _verify_workspace_access(workspace_id, user_id)
    rows = await db_knowledge.list_versions(
        workspace_id=workspace_id,
        doc_key=doc,
        limit=limit,
        before=before,
    )
    return {"items": list(rows)}


@router.get("/knowledge/{workspace_id}/{doc}/versions/{n}")
@handle_api_exceptions("get knowledge version", logger)
async def get_knowledge_version_endpoint(
    workspace_id: str,
    doc: str,
    n: int,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.database import knowledge as db_knowledge
    from src.dalton.settings import is_dalton_supabase_auth_enabled
    from src.dalton.sharing import require_workspace_reader

    if is_dalton_supabase_auth_enabled():
        await require_workspace_reader(workspace_id, user_id)
    else:
        await _verify_workspace_access(workspace_id, user_id)
    row = await db_knowledge.get_version(
        workspace_id=workspace_id,
        doc_key=doc,
        version_no=n,
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Knowledge version not found")
    return row


@router.get("/knowledge/{workspace_id}/{doc}/diff")
@handle_api_exceptions("diff knowledge versions", logger)
async def diff_knowledge_versions_endpoint(
    workspace_id: str,
    doc: str,
    user_id: CurrentUserId,
    from_version: int = Query(..., alias="from"),
    to_version: int = Query(..., alias="to"),
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.knowledge import service as knowledge_service
    from src.dalton.settings import is_dalton_supabase_auth_enabled
    from src.dalton.sharing import require_workspace_reader

    if is_dalton_supabase_auth_enabled():
        await require_workspace_reader(workspace_id, user_id)
    else:
        await _verify_workspace_access(workspace_id, user_id)
    diffs = await knowledge_service.diff_versions(
        workspace_id=workspace_id,
        doc_key=doc,
        from_version=from_version,
        to_version=to_version,
    )
    return {
        "workspace_id": workspace_id,
        "doc": doc,
        "from_version": from_version,
        "to_version": to_version,
        "diffs": diffs,
    }


@router.post("/knowledge/{workspace_id}/{doc}/import")
@handle_api_exceptions("import knowledge document", logger)
async def import_knowledge_document_endpoint(
    workspace_id: str,
    doc: str,
    body: KnowledgeImportRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_pm_user(user_id)
    await _verify_workspace_access(workspace_id, user_id)
    from src.dalton.knowledge import service as knowledge_service

    provenance = [
        r if isinstance(r, dict) else {"kind": "note", "ref": str(r)}
        for r in (body.evidence_refs or [])
    ]
    return await knowledge_service.import_knowledge_doc(
        user_id=user_id,
        workspace_id=workspace_id,
        doc_key=doc,
        content=body.content,
        reason=body.reason,
        provenance=provenance,
    )


@router.get("/verdicts")
@handle_api_exceptions("list verdicts", logger)
async def list_verdicts_endpoint(
    user_id: CurrentUserId,
    workspace_id: str | None = Query(default=None),
    since: str | None = Query(default=None),
    until: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.database import verdicts as verdicts_db
    from src.dalton.settings import is_dalton_supabase_auth_enabled
    from src.dalton.sharing import require_workspace_reader

    target_user_id = user_id
    if workspace_id:
        if is_dalton_supabase_auth_enabled():
            workspace = await require_workspace_reader(workspace_id, user_id)
        else:
            workspace = await _verify_workspace_access(workspace_id, user_id)
        target_user_id = str((workspace or {}).get("user_id") or user_id)
    items = await verdicts_db.list_user_verdicts(
        user_id=target_user_id,
        workspace_id=workspace_id,
        since=since,
        until=until,
        limit=limit,
    )
    return {"items": items}


@router.get("/publications")
@handle_api_exceptions("list publications", logger)
async def list_publications_endpoint(
    user_id: CurrentUserId,
    workspace_id: str | None = Query(default=None),
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.database import publications as pub_db
    from src.dalton.settings import is_dalton_supabase_auth_enabled
    from src.dalton.sharing import require_workspace_reader

    target_user_id: str | None = user_id
    if workspace_id:
        if is_dalton_supabase_auth_enabled():
            workspace = await require_workspace_reader(workspace_id, user_id)
        else:
            workspace = await _verify_workspace_access(workspace_id, user_id)
        target_user_id = str((workspace or {}).get("user_id") or user_id)
    items = await pub_db.list_publications(
        workspace_id=workspace_id, user_id=target_user_id
    )
    return {"items": items}


@router.get("/publications/{publication_id}")
@handle_api_exceptions("get publication", logger)
async def get_publication_endpoint(
    publication_id: str,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.database import publications as pub_db
    from src.dalton.settings import is_dalton_supabase_auth_enabled
    from src.dalton.sharing import require_team_reader, require_workspace_reader

    row = await pub_db.get_publication(publication_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Publication not found")
    if is_dalton_supabase_auth_enabled():
        if row.get("workspace_id"):
            await require_workspace_reader(str(row["workspace_id"]), user_id)
            pub_owner = str(row.get("user_id") or "").strip()
            if pub_owner and pub_owner != str(user_id):
                await require_team_reader(pub_owner)
        else:
            await require_team_reader(user_id)
            if str(row.get("user_id")) != str(user_id):
                raise HTTPException(status_code=403, detail="Forbidden")
    elif str(row.get("user_id")) != str(user_id):
        raise HTTPException(status_code=404, detail="Publication not found")
    return row


@router.get("/publish-requests")
@handle_api_exceptions("list publish requests", logger)
async def list_publish_requests_endpoint(
    user_id: CurrentUserId,
    status: str = Query(default="awaiting_pm"),
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.database import publications as pub_db

    items = await pub_db.list_pending(user_id=user_id, status=status)
    return {"items": items}


@router.put("/automations/{name}")
@handle_api_exceptions("schedule dalton automation", logger)
async def put_dalton_automation_endpoint(
    name: str,
    body: DaltonAutomationWriteRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.auth import resolve_caller_home_workspace_id
    from src.dalton.autonomy.schedule import AutomationLockError
    from src.dalton.company_identity import is_company_system_user
    from src.dalton.tools.director_tools import schedule_dalton_automation_helper

    raw_body_dict = body.model_dump(exclude_none=True)
    spec = body.entry or body.spec or body.model_dump(exclude={"workspace_id", "entry", "spec"}, exclude_none=True)
    if isinstance(spec, dict):
        extra_fields = body.model_extra or {}
        for nullable_key in ("llm_model", "reasoning_effort"):
            if nullable_key in extra_fields and extra_fields[nullable_key] is None and nullable_key not in spec:
                spec = {**spec, nullable_key: None}
        if "llm_model" in spec and isinstance(spec["llm_model"], str):
            cleaned_model = spec["llm_model"].strip()
            spec = {
                **spec,
                "llm_model": (
                    None
                    if cleaned_model.lower() in ("", "default", "clear")
                    else cleaned_model
                ),
            }
    if (
        isinstance(spec, dict)
        and "automation_id" in raw_body_dict
        and "automation_id" not in spec
    ):
        spec = {**spec, "automation_id": raw_body_dict["automation_id"]}
    for payload in (raw_body_dict, spec if isinstance(spec, dict) else {}):
        if str(payload.get("scope") or "").strip().lower() == "company":
            raise HTTPException(
                status_code=403,
                detail="Company automations cannot be created or transferred via this endpoint",
            )
        if "user_id" in payload and (
            is_company_system_user(payload.get("user_id"))
            or str(payload.get("user_id") or "").strip() not in ("", user_id)
        ):
            raise HTTPException(
                status_code=403,
                detail="Cannot override automation owner user_id",
            )
    raw_ws = body.workspace_id if body.workspace_id is not None else (spec or {}).get("workspace_id")
    ws_str = str(raw_ws or "").strip()
    if not ws_str or ws_str.lower() == "home":
        resolved_ws_id = await resolve_caller_home_workspace_id(user_id)
    else:
        await _verify_workspace_access(ws_str, user_id)
        resolved_ws_id = ws_str
    from src.dalton.services.report_delivery import ReportDeliveryError
    from src.server.services.automations.lifecycle import AutomationRefusal

    try:
        return await schedule_dalton_automation_helper(
            user_id=user_id,
            name=name,
            spec=spec,
            workspace_id=resolved_ws_id,
            via_rest=True,
        )
    except AutomationRefusal as exc:
        if exc.field == "reasoning_effort":
            raise HTTPException(status_code=422, detail=str(exc)) from None
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ReportDeliveryError as exc:
        from src.server.app.automations import _report_delivery_http_error

        raise _report_delivery_http_error(exc) from None
    except AutomationLockError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/coverage/board")
@handle_api_exceptions("get coverage board", logger)
async def get_coverage_board_endpoint(
    user_id: CurrentUserId,
    tier: str = Query(default="all"),
    stale_only: bool = Query(default=False),
) -> dict[str, Any]:
    from src.dalton.settings import is_coverage_units_enabled

    if is_coverage_units_enabled():
        uid = await _require_coverage_team_member(user_id)
    else:
        _require_dalton_enabled()
        uid = str(user_id or "").strip()
        if not uid:
            raise HTTPException(status_code=401, detail="Authentication required")
    from src.dalton.autonomy.board import build_coverage_board

    return await build_coverage_board(
        user_id=uid,
        tier=tier,
        stale_only=stale_only,
    )


# ---------------------------------------------------------------------------
# 行业层 P4：覆盖单元视图（只读）。列表响应同时是开关状态的下发通道。
# ---------------------------------------------------------------------------


async def _require_coverage_team_member(user_id: str | None) -> str:
    """Enforce internal/admin access on every coverage-unit endpoint (C8)."""
    _require_dalton_enabled()
    from src.dalton.access_tiers import is_internal_or_admin

    uid = str(user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")
    if not await is_internal_or_admin(uid):
        raise HTTPException(
            status_code=403,
            detail="Only internal or admin team members can access coverage units.",
        )
    return uid


@router.get("/coverage/units")
@handle_api_exceptions("list coverage units", logger)
async def list_coverage_units_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    from src.dalton.settings import is_coverage_units_enabled

    # 开关关闭返回 200 + {"enabled": false} 而不是 404：列表接口兼任前端
    # 获知开关状态的通道，404 会让"未启用"与"Dalton 未开启/路由不存在"
    # 在查询层无法区分，正常状态被迫走错误处理路径。外部用户也据此看到功能关闭，
    # 不会撞上 403。
    _require_dalton_enabled()
    if not is_coverage_units_enabled():
        if not str(user_id or "").strip():
            raise HTTPException(status_code=401, detail="Authentication required")
        return {"enabled": False}
    uid = await _require_coverage_team_member(user_id)
    from src.dalton.autonomy.units_view import build_units_listing

    return await build_units_listing(uid)


@router.get("/coverage/units/{unit_id}")
@handle_api_exceptions("get coverage unit detail", logger)
async def get_coverage_unit_detail_endpoint(
    unit_id: str,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    # 详情在开关关闭时一律 404：未启用的功能里不存在"单元详情"这种资源，
    # 与不可见单元同一语义（不泄漏存在性）。
    _require_coverage_units_enabled()
    uid = await _require_coverage_team_member(user_id)
    from src.dalton.autonomy.units_view import UnitNotFound, build_unit_detail

    try:
        return await build_unit_detail(uid, unit_id)
    except UnitNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# 行业层 P5：覆盖单元的登记 / 绑定 / 解绑 / 归档（写路径）。只调用 P0 的
# 服务函数（`src/dalton/coverage/units.py`），校验与事务都在服务层；这里
# 只做开关门控与 ValueError → 4xx 的映射。开关关闭时与详情同一语义：
# 一律 404（开关状态本身只由列表接口下发），且不触任何服务函数。
# ---------------------------------------------------------------------------


def _require_coverage_units_enabled() -> None:
    _require_dalton_enabled()
    from src.dalton.settings import is_coverage_units_enabled

    if not is_coverage_units_enabled():
        raise HTTPException(status_code=404, detail="coverage units disabled")


def _coverage_unit_http_error(exc: ValueError) -> HTTPException:
    from src.dalton.coverage.unit_errors import (
        classify_coverage_unit_error,
        coverage_unit_error_detail,
    )

    _code, status = classify_coverage_unit_error(exc)
    # detail 带稳定错误码（冲突时附脱敏后的胜出单元信息），前端据此选 i18n 文案。
    return HTTPException(status_code=status, detail=coverage_unit_error_detail(exc))


@router.post("/coverage/units")
@handle_api_exceptions("register coverage unit", logger)
async def register_coverage_unit_endpoint(
    body: CoverageUnitRegisterRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    from src.dalton.coverage.units import (
        authorize_coverage_unit_registration,
        register_coverage_unit,
    )

    uid = await authorize_coverage_unit_registration(user_id)

    try:
        kwargs: dict[str, Any] = {
            "kind": body.kind,
            "slug": body.slug,
            "display_name": body.display_name,
            "ticker": body.ticker,
            "research_tz": body.research_tz,
        }
        if body.workspace_id is not None and str(body.workspace_id).strip():
            kwargs["workspace_id"] = body.workspace_id
        return await register_coverage_unit(uid, **kwargs)
    except ValueError as exc:
        raise _coverage_unit_http_error(exc) from exc


@router.post("/coverage/units/{unit_id}/bind")
@handle_api_exceptions("bind coverage unit workspace", logger)
async def bind_coverage_unit_endpoint(
    unit_id: str,
    body: CoverageUnitBindRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_coverage_units_enabled()
    uid = await _require_coverage_team_member(user_id)
    from src.dalton.coverage.units import bind_coverage_unit_workspace

    try:
        return await bind_coverage_unit_workspace(unit_id, body.workspace_id, uid)
    except ValueError as exc:
        raise _coverage_unit_http_error(exc) from exc


@router.post("/coverage/units/{unit_id}/unbind")
@handle_api_exceptions("unbind coverage unit workspace", logger)
async def unbind_coverage_unit_endpoint(
    unit_id: str,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_coverage_units_enabled()
    uid = await _require_coverage_team_member(user_id)
    from src.dalton.coverage.units import unbind_coverage_unit_workspace

    try:
        return await unbind_coverage_unit_workspace(unit_id, uid)
    except ValueError as exc:
        raise _coverage_unit_http_error(exc) from exc


@router.post("/coverage/units/{unit_id}/archive")
@handle_api_exceptions("archive coverage unit", logger)
async def archive_coverage_unit_endpoint(
    unit_id: str,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_coverage_units_enabled()
    uid = await _require_coverage_team_member(user_id)
    from src.dalton.coverage.units import archive_coverage_unit

    try:
        return await archive_coverage_unit(unit_id, uid)
    except ValueError as exc:
        raise _coverage_unit_http_error(exc) from exc


@router.get("/autonomy/report")
@handle_api_exceptions("get autonomy weekly report", logger)
async def get_autonomy_report_endpoint(
    user_id: CurrentUserId,
    week: str | None = Query(default=None),
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.autonomy.report import generate_weekly_autonomy_report

    return await generate_weekly_autonomy_report(user_id=user_id, week=week)


async def _resolve_tracking_workspace_owner(
    workspace_id: str,
    user_id: str,
    *,
    require_write: bool,
) -> tuple[str, bool]:
    """Verify workspace access for tracking and return ``(task_owner_user_id, can_edit)``."""
    _require_dalton_enabled()
    from src.dalton.access_tiers import is_admin_user
    from src.dalton.autonomy.tracking import resolve_workspace_tracking_owner
    from src.dalton.database.coverage_units import get_active_unit_by_workspace
    from src.dalton.settings import (
        is_coverage_units_enabled,
        is_dalton_auth_enabled,
    )
    from src.dalton.sharing import (
        EXTERNAL_OWNED_ADMIN_WRITE_FORBIDDEN_DETAIL,
        ColleagueAccessRevokedError,
        require_workspace_access,
        require_workspace_reader,
    )
    from src.server.database import workspace as ws_db

    uid = str(user_id or "").strip()
    is_pm = await is_admin_user(uid, include_config_defaults=True)
    units_on = is_coverage_units_enabled()

    if is_dalton_auth_enabled():
        from src.dalton.access_tiers import classify_owner_tier

        workspace = await require_workspace_reader(workspace_id, uid)
        ws_owner = str((workspace or {}).get("user_id") or uid).strip()
        if ws_owner != uid:
            owner_tier = await classify_owner_tier(ws_owner)
            if owner_tier == "unknown":
                raise HTTPException(
                    status_code=404,
                    detail="Workspace not found",
                )
            if owner_tier == "external":
                # External-owned workspaces are read-only even for admins, so
                # tracking stays under the owner's control.
                if require_write:
                    raise HTTPException(
                        status_code=403,
                        detail=EXTERNAL_OWNED_ADMIN_WRITE_FORBIDDEN_DETAIL,
                    )
                task_owner = await resolve_workspace_tracking_owner(
                    workspace_id, workspace
                )
                return (task_owner or ws_owner), False

        unit = (
            await get_active_unit_by_workspace(workspace_id)
            if units_on
            else None
        )
        task_owner = (
            str(
                unit.get("lead_analyst_user_id")
                or unit.get("owner_user_id")
                or ""
            ).strip()
            if unit is not None
            else ""
        ) or ws_owner

        if unit is not None:
            if is_pm:
                can_edit = True
            elif uid == task_owner:
                try:
                    await require_workspace_access(
                        workspace_id,
                        uid,
                        channel="web",
                        need="write",
                        workspace=workspace,
                    )
                    can_edit = True
                except (HTTPException, ColleagueAccessRevokedError):
                    can_edit = False
            else:
                can_edit = False
        else:
            can_edit = (ws_owner == uid) or is_pm

        if require_write and not can_edit:
            detail = (
                "Only unit lead analyst or PM may modify tracking"
                if unit is not None
                else "Only workspace owner or PM may modify tracking"
            )
            raise HTTPException(status_code=403, detail=detail)
        return task_owner, can_edit

    try:
        workspace = await _verify_workspace_access(workspace_id, uid)
    except HTTPException as exc:
        if exc.status_code == 403 and is_pm:
            ws = await ws_db.get_workspace(workspace_id)
            if ws is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Workspace '{workspace_id}' not found",
                ) from exc
            task_owner = await resolve_workspace_tracking_owner(workspace_id, ws)
            return (task_owner or str(ws.get("user_id") or uid).strip()), True
        raise

    ws_owner = str((workspace or {}).get("user_id") or uid).strip()
    unit = await get_active_unit_by_workspace(workspace_id) if units_on else None
    task_owner = (
        str(
            unit.get("lead_analyst_user_id") or unit.get("owner_user_id") or ""
        ).strip()
        if unit is not None
        else ""
    ) or ws_owner
    can_edit = True
    if unit is not None and not is_pm and uid != task_owner:
        can_edit = False
        if require_write:
            raise HTTPException(
                status_code=403,
                detail="Only unit lead analyst or PM may modify tracking",
            )
    return task_owner, can_edit


@router.get("/tracking/{workspace_id}")
@handle_api_exceptions("get workspace tracking status", logger)
async def get_workspace_tracking_endpoint(
    workspace_id: str,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    from src.dalton.autonomy.schedule import AutomationLockError
    from src.dalton.autonomy.tracking import get_tracking_status

    from src.dalton.coverage.identity import CoverageIdentityUnavailableError

    owner_id, can_edit = await _resolve_tracking_workspace_owner(
        workspace_id,
        user_id,
        require_write=False,
    )
    try:
        res = await get_tracking_status(
            owner_id,
            workspace_id,
            viewer_user_id=str(user_id).strip(),
        )
    except CoverageIdentityUnavailableError as exc:
        logger.warning(
            "[dalton.router] coverage identity unavailable getting tracking for %s: %s",
            workspace_id,
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail={
                "error": "coverage_identity_unavailable",
                "message": "工作区覆盖身份暂时无法解析（覆盖登记表查询失败），请稍后重试。",
            },
        ) from exc
    except AutomationLockError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    is_not_applicable = res.get("status") == "not_applicable"
    return {**res, "can_edit": False if is_not_applicable else can_edit}


@router.post("/tracking/{workspace_id}")
@handle_api_exceptions("update workspace tracking status", logger)
async def update_workspace_tracking_endpoint(
    workspace_id: str,
    body: WorkspaceTrackingUpdateRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    from src.dalton.autonomy.schedule import AutomationLockError
    from src.dalton.autonomy.tracking import (
        disable_tracking,
        enable_tracking,
        system_job_viewer_context,
    )
    from src.dalton.coverage.identity import CoverageIdentityUnavailableError
    from src.dalton.services.company_automations import automation_history_context

    owner_id, _ = await _resolve_tracking_workspace_owner(
        workspace_id,
        user_id,
        require_write=True,
    )
    try:
        with (
            system_job_viewer_context(str(user_id).strip()),
            automation_history_context(
                actor_user_id=str(user_id).strip(),
                skip_if_unchanged=True,
            ),
        ):
            if body.enabled:
                res = await enable_tracking(
                    owner_id,
                    workspace_id,
                    tier=body.tier,
                    force=bool(body.override_pause_versions),
                    respect_user_pause=True,
                    override_pause_versions=body.override_pause_versions,
                )
            else:
                res = await disable_tracking(owner_id, workspace_id)
    except CoverageIdentityUnavailableError as exc:
        logger.warning(
            "[dalton.router] coverage identity unavailable updating tracking for %s: %s",
            workspace_id,
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail={
                "error": "coverage_identity_unavailable",
                "message": "工作区覆盖身份暂时无法解析（覆盖登记表查询失败），请稍后重试。",
            },
        ) from exc
    except AutomationLockError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {**res, "can_edit": True}


# ---------------------------------------------------------------------------
# Unified System Jobs (`/api/v1/dalton/system-jobs`)
# ---------------------------------------------------------------------------


async def _authorize_system_job_mutation(key: str, user_id: str) -> str:
    """Resolve effective owner ``user_id`` for company/sector/data jobs; Home/host/ops permissions are enforced in ``system_jobs``."""
    _require_dalton_enabled()
    from src.dalton.access_tiers import get_primary_admin_user_id, get_user_tier
    from src.dalton.autonomy.system_jobs import (
        _resolve_company_workspace_id,
        _resolve_sector_unit_for_key,
        classify_system_job_key,
    )

    cleaned_key_lower = str(key or "").strip().lower()
    if cleaned_key_lower.startswith("data:"):
        require_capability(CapabilityId.DATA_JOBS)
    elif cleaned_key_lower.startswith(("ops-", "ops:")):
        require_capability(CapabilityId.RESEARCHDATA_BRIDGE)

    try:
        scope, target = classify_system_job_key(key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if scope == "data":
        require_capability(CapabilityId.DATA_JOBS)
        if await get_user_tier(str(user_id).strip()) not in ("admin", "internal"):
            raise HTTPException(
                status_code=403,
                detail="仅内部成员可操作公司公共数据任务",
            )
        primary_admin = await get_primary_admin_user_id()
        if not primary_admin:
            raise HTTPException(
                status_code=503,
                detail="未配置主管理员，无法操作数据任务",
            )
        return primary_admin

    if scope == "ops":
        require_capability(CapabilityId.RESEARCHDATA_BRIDGE)
        return str(user_id).strip()

    if scope in ("home", "host"):
        return str(user_id).strip()

    if scope == "sector":
        # sector:<slug|unit_id> 的目标是覆盖单元，不是 ticker 也不是工作区
        # ID（codex r2 #4）：按当前用户解析单元，再对单元当前绑定的工作区
        # 做原有的跟踪权限校验。
        from src.dalton.coverage.identity import CoverageIdentityUnavailableError

        try:
            unit = await _resolve_sector_unit_for_key(
                str(user_id).strip(), target, include_all_for_pm=True
            )
        except CoverageIdentityUnavailableError as exc:
            logger.warning(
                "[dalton.router] coverage identity unavailable resolving sector %s: %s",
                key,
                exc,
            )
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "coverage_identity_unavailable",
                    "message": "工作区覆盖身份暂时无法解析（覆盖登记表查询失败），请稍后重试。",
                },
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        sector_ws = str(unit.get("workspace_id") or "").strip()
        if not sector_ws:
            raise HTTPException(
                status_code=404,
                detail=f"行业单元 {target} 未绑定工作区，无可开关的跟踪任务。",
            )
        owner_id, _ = await _resolve_tracking_workspace_owner(
            sector_ws,
            user_id,
            require_write=True,
        )
        return owner_id

    try:
        ws_id = await _resolve_company_workspace_id(user_id, target)
    except CoverageIdentityUnavailableError as exc:
        logger.warning(
            "[dalton.router] coverage identity unavailable resolving company %s: %s",
            key,
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail={
                "error": "coverage_identity_unavailable",
                "message": "工作区覆盖身份暂时无法解析（覆盖登记表查询失败），请稍后重试。",
            },
        ) from exc
    owner_id, _ = await _resolve_tracking_workspace_owner(
        ws_id,
        user_id,
        require_write=True,
    )
    return owner_id


@router.get("/system-jobs")
@handle_api_exceptions("list dalton system jobs", logger)
async def list_system_jobs_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.autonomy.schedule import AutomationLockError
    from src.dalton.autonomy.system_jobs import list_system_jobs

    try:
        return await list_system_jobs(str(user_id).strip())
    except AutomationLockError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/system-jobs/{key}")
@handle_api_exceptions("toggle dalton system job", logger)
async def toggle_system_job_endpoint(
    key: str,
    body: SystemJobToggleRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    from src.dalton.autonomy.schedule import AutomationLockError
    from src.dalton.autonomy.system_jobs import classify_system_job_key, toggle_system_job
    from src.dalton.coverage.identity import CoverageIdentityUnavailableError

    owner_id = await _authorize_system_job_mutation(key, user_id)
    scope, _ = classify_system_job_key(key)
    try:
        if scope == "data":
            return await toggle_system_job(
                owner_id,
                key,
                enabled=body.enabled,
                notify_routes=body.notify_routes,
                cron_expr=body.cron_expr,
                timezone=body.timezone,
                actor_user_id=str(user_id).strip(),
                force=True,
                respect_user_pause=False,
            )
        if (
            body.notify_routes is not None
            or body.cron_expr is not None
            or body.timezone is not None
        ):
            raise HTTPException(
                status_code=400,
                detail="仅公司公共数据任务支持通过此接口修改 notify_routes、cron_expr 或 timezone",
            )
        if body.enabled is None:
            raise HTTPException(status_code=400, detail="enabled 不能为空")
        from src.dalton.services.company_automations import automation_history_context

        with automation_history_context(
            actor_user_id=str(user_id).strip(),
            skip_if_unchanged=True,
        ):
            return await toggle_system_job(
                owner_id,
                key,
                enabled=body.enabled,
                force=True,
                respect_user_pause=False,
                viewer_user_id=str(user_id).strip(),
            )
    except CoverageIdentityUnavailableError as exc:
        logger.warning(
            "[dalton.router] coverage identity unavailable toggling system job %s: %s",
            key,
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail={
                "error": "coverage_identity_unavailable",
                "message": "工作区覆盖身份暂时无法解析（覆盖登记表查询失败），请稍后重试。",
            },
        ) from exc
    except AutomationLockError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/system-jobs/{key}/run")
@handle_api_exceptions("run dalton system job now", logger)
async def run_system_job_now_endpoint(
    key: str,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    from src.dalton.autonomy.schedule import AutomationLockError
    from src.dalton.autonomy.system_jobs import classify_system_job_key, run_system_job_now
    from src.dalton.coverage.identity import CoverageIdentityUnavailableError

    owner_id = await _authorize_system_job_mutation(key, user_id)
    from src.dalton.maintenance_gate import enforce_maintenance_admission

    enforce_maintenance_admission(context=f"system_job_run:{key}")
    scope, _ = classify_system_job_key(key)
    try:
        if scope == "data":
            return await run_system_job_now(
                owner_id,
                key,
                actor_user_id=str(user_id).strip(),
            )
        from src.dalton.services.company_automations import automation_history_context

        with automation_history_context(
            actor_user_id=str(user_id).strip(),
            skip_if_unchanged=True,
        ):
            return await run_system_job_now(
                owner_id,
                key,
                actor_user_id=str(user_id).strip(),
            )
    except CoverageIdentityUnavailableError as exc:
        logger.warning(
            "[dalton.router] coverage identity unavailable toggling system job %s: %s",
            key,
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail={
                "error": "coverage_identity_unavailable",
                "message": "工作区覆盖身份暂时无法解析（覆盖登记表查询失败），请稍后重试。",
            },
        ) from exc
    except AutomationLockError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/system-jobs/{key}/rollback")
@handle_api_exceptions("rollback dalton system job", logger)
async def rollback_system_job_endpoint(
    key: str,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    from src.dalton.autonomy.schedule import AutomationLockError
    from src.dalton.autonomy.system_jobs import (
        classify_system_job_key,
        rollback_data_task_config,
    )
    from src.dalton.coverage.identity import CoverageIdentityUnavailableError

    await _authorize_system_job_mutation(key, user_id)
    scope, target = classify_system_job_key(key)
    if scope != "data":
        raise HTTPException(
            status_code=400,
            detail="仅公司公共数据任务支持按版本链回退",
        )
    try:
        return await rollback_data_task_config(
            actor_user_id=str(user_id).strip(),
            job_key=target,
        )
    except CoverageIdentityUnavailableError as exc:
        logger.warning(
            "[dalton.router] coverage identity unavailable toggling system job %s: %s",
            key,
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail={
                "error": "coverage_identity_unavailable",
                "message": "工作区覆盖身份暂时无法解析（覆盖登记表查询失败），请稍后重试。",
            },
        ) from exc
    except AutomationLockError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Per-User Coverage & Earnings Calendar (`/api/v1/dalton/coverage*`, `/api/v1/dalton/earnings/calendar*`)
# ---------------------------------------------------------------------------


def _parse_tickers_payload(tickers: list[str] | str) -> list[str]:
    if isinstance(tickers, str):
        return [part.strip() for part in tickers.replace(";", ",").split(",") if part.strip()]
    out: list[str] = []
    for item in tickers or []:
        if isinstance(item, str):
            for sub in item.replace(";", ",").split(","):
                if sub.strip():
                    out.append(sub.strip())
    return out


@router.get("/coverage")
@handle_api_exceptions("get user coverage", logger)
async def get_user_coverage_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.coverage import list_user_coverage_summary

    return await list_user_coverage_summary(str(user_id).strip())


@router.post("/coverage")
@handle_api_exceptions("mutate user coverage", logger)
async def mutate_user_coverage_endpoint(
    body: CoverageMutateRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.coverage import CoverageDataSourceError
    from src.dalton.watchlist.service import (
        WatchlistMutationService,
        WatchlistScopeChangedError,
    )

    uid = str(user_id).strip()
    act = str(body.action or "").strip().lower()
    tickers = _parse_tickers_payload(body.tickers) if body.tickers is not None else []
    if not tickers and not body.snapshot_id:
        raise HTTPException(status_code=400, detail="tickers is required")

    svc = WatchlistMutationService()
    try:
        if act == "add":
            return await svc.execute_mutation(
                uid,
                action="add",
                snapshot_id=body.snapshot_id,
                tickers=tickers or None,
                tier=body.tier if body.tier is not None else (None if body.snapshot_id else "watch"),
                override_user_pause=body.override_user_pause,
                source="ui",
            )
        if act == "remove":
            return await svc.execute_mutation(
                uid,
                action="remove",
                snapshot_id=body.snapshot_id,
                tickers=tickers or None,
                source="ui",
            )
        if act == "set_tier":
            res = await svc.execute_mutation(
                uid,
                action="set_tier",
                snapshot_id=body.snapshot_id,
                tickers=tickers or None,
                tier=body.tier if body.tier is not None else (None if body.snapshot_id else "watch"),
                override_user_pause=body.override_user_pause,
                source="ui",
            )
            res.setdefault("delta_schedule", [])
            return res
    except WatchlistScopeChangedError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    except CoverageDataSourceError as exc:
        raise HTTPException(status_code=503, detail=exc.to_dict()) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    raise HTTPException(
        status_code=400,
        detail=f"Unsupported action {body.action!r}; must be 'add', 'remove', or 'set_tier'",
    )


@router.get("/coverage/groups")
@handle_api_exceptions("list user coverage groups", logger)
async def list_user_coverage_groups_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.coverage import list_user_coverage_summary

    summary = await list_user_coverage_summary(str(user_id).strip())
    groups_out: dict[str, Any] = {
        "ok": True,
        "user_id": str(user_id).strip(),
        "groups": summary.get("groups") or [],
    }
    if summary.get("units_unavailable"):
        groups_out["units_unavailable"] = True
    return groups_out


@router.post("/coverage/groups/preview")
@handle_api_exceptions("preview user coverage group", logger)
async def preview_user_coverage_group_endpoint(
    body: CoverageGroupPreviewRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.coverage import CoverageDataSourceError
    from src.dalton.watchlist.service import WatchlistMutationService

    uid = str(user_id).strip()
    try:
        preview = await WatchlistMutationService().preview_mutation(
            uid,
            action="add_group",
            label=body.label,
            criteria=body.criteria,
            default_tier=body.default_tier,
            auto_refresh=body.auto_refresh,
        )
        companies = list((preview.get("prevalidated") or {}).values())
        return {
            **preview,
            "label": preview.get("group_label") or body.label,
            "criteria": preview.get("criteria") if preview.get("criteria") is not None else body.criteria,
            "matched_tickers": list(preview.get("target_tickers") or []),
            "companies": companies,
            "rejected": list(preview.get("not_found") or []),
        }
    except CoverageDataSourceError as exc:
        raise HTTPException(status_code=503, detail=exc.to_dict()) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/coverage/groups")
@handle_api_exceptions("create user coverage group", logger)
async def create_user_coverage_group_endpoint(
    body: CoverageGroupCreateRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.coverage import CoverageDataSourceError, add_coverage_group
    from src.dalton.watchlist.service import WatchlistScopeChangedError

    try:
        return await add_coverage_group(
            str(user_id).strip(),
            label=body.label,
            criteria=body.criteria,
            default_tier=body.default_tier,
            auto_refresh=body.auto_refresh,
            snapshot_id=body.snapshot_id,
        )
    except WatchlistScopeChangedError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    except CoverageDataSourceError as exc:
        raise HTTPException(status_code=503, detail=exc.to_dict()) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/coverage/groups/{group_id}")
@handle_api_exceptions("delete user coverage group", logger)
async def delete_user_coverage_group_endpoint(
    group_id: str,
    user_id: CurrentUserId,
    snapshot_id: str | None = Query(default=None),
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.coverage import remove_coverage_group
    from src.dalton.watchlist.service import WatchlistScopeChangedError

    try:
        res = await remove_coverage_group(
            str(user_id).strip(),
            group_id,
            snapshot_id=snapshot_id,
        )
    except WatchlistScopeChangedError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    if not res.get("ok") or res.get("deleted") is False:
        raise HTTPException(status_code=404, detail=str(res.get("error") or "Group not found"))
    return res


@router.post("/coverage/groups/{group_id}/resolve")
@handle_api_exceptions("resolve user coverage group", logger)
async def resolve_user_coverage_group_endpoint(
    group_id: str,
    user_id: CurrentUserId,
    snapshot_id: str | None = Query(default=None),
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.coverage import CoverageDataSourceError, resolve_coverage_group
    from src.dalton.watchlist.service import WatchlistScopeChangedError

    try:
        res = await resolve_coverage_group(
            str(user_id).strip(),
            group_id,
            snapshot_id=snapshot_id,
            allow_internal=False,
        )
    except WatchlistScopeChangedError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    except CoverageDataSourceError as exc:
        raise HTTPException(status_code=503, detail=exc.to_dict()) from exc
    except ValueError as exc:
        msg = str(exc)
        status = 404 if "not found" in msg.lower() else 400
        raise HTTPException(status_code=status, detail=msg) from exc
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=str(res.get("error") or "Group not found"))
    return res


@router.get("/earnings/calendar")
@handle_api_exceptions("get user earnings calendar", logger)
async def get_user_earnings_calendar_endpoint(
    user_id: CurrentUserId,
    from_date: str | None = Query(default=None, alias="from"),
    to_date: str | None = Query(default=None, alias="to"),
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.coverage import query_user_earnings_calendar

    return await query_user_earnings_calendar(
        str(user_id).strip(),
        from_date=from_date,
        to_date=to_date,
    )


@router.put("/earnings/calendar/mirror")
@handle_api_exceptions("publish user earnings calendar mirror", logger)
async def put_user_earnings_calendar_mirror_endpoint(
    body: EarningsCalendarMirrorRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.coverage import publish_user_earnings_calendar_mirror

    if isinstance(body.ledger, dict):
        ledger_payload = body.ledger
    else:
        dumped = body.model_dump(exclude={"ledger"}, exclude_none=True)
        ledger_payload = dumped

    try:
        return await publish_user_earnings_calendar_mirror(
            str(user_id).strip(),
            ledger_payload,
        )
    except ValueError as exc:
        msg = str(exc)
        if "1 MB" in msg or "exceeds" in msg:
            raise HTTPException(status_code=413, detail=msg) from exc
        raise HTTPException(status_code=400, detail=msg) from exc


class InviteCreateRequest(BaseModel):
    tier: str | None = None


class InviteCheckRequest(BaseModel):
    token: str


class InviteRedeemRequest(BaseModel):
    token: str
    username: str
    password: str


_invite_optional_bearer = HTTPBearer(auto_error=False)


async def _resolve_invite_creator_user_id(
    request: Request,
    body: InviteCreateRequest | None = None,
    credentials: HTTPAuthorizationCredentials | None = Depends(
        _invite_optional_bearer
    ),
) -> str:
    """Require interactive admin web session for ``internal``/``admin`` invites; keep ``CurrentUserId`` for ``external``."""
    raw_tier = body.tier if body is not None else None
    target_tier = (
        str(raw_tier if raw_tier is not None else "external").strip().lower()
        or "external"
    )
    if target_tier in ("internal", "admin"):
        return await require_deployment_admin_session(request, credentials)
    return await get_current_user_id(request, credentials)


@router.post("/invites")
@handle_api_exceptions("create dalton invite", logger)
async def create_invite_endpoint(
    user_id: Annotated[str, Depends(_resolve_invite_creator_user_id)],
    body: InviteCreateRequest | None = None,
) -> dict[str, Any]:
    from src.dalton.invites import create_invite_for_pm

    return await create_invite_for_pm(
        user_id,
        tier=body.tier if body is not None else None,
    )


@router.get("/invites")
@handle_api_exceptions("list dalton invites", logger)
async def list_invites_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    from src.dalton.invites import MAX_ACTIVE_INVITES_PER_USER, list_invites_for_pm

    invites = await list_invites_for_pm(user_id)
    active_count = sum(1 for item in invites if item.get("status") == "pending")
    return {
        "invites": invites,
        "active_count": active_count,
        "max_active": MAX_ACTIVE_INVITES_PER_USER,
    }


@router.delete("/invites/{invite_id}")
@handle_api_exceptions("revoke dalton invite", logger)
async def revoke_invite_endpoint(
    invite_id: str,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    from src.dalton.invites import revoke_invite_for_pm

    return await revoke_invite_for_pm(user_id, invite_id)


@router.post("/invites/check")
@handle_api_exceptions("check dalton invite token", logger)
async def check_invite_endpoint(
    body: InviteCheckRequest,
    request: Request = None,  # type: ignore[assignment]
) -> dict[str, Any]:
    from src.dalton.invites import check_invite_token, enforce_invite_rate_limit

    await enforce_invite_rate_limit(request, action="check")
    return await check_invite_token(body.token)


@router.post("/invites/redeem")
@handle_api_exceptions("redeem dalton invite token", logger)
async def redeem_invite_endpoint(
    body: InviteRedeemRequest,
    request: Request = None,  # type: ignore[assignment]
) -> dict[str, Any]:
    from src.dalton.auth_guards import raise_invites_disabled_in_oss
    from src.dalton.invites import enforce_invite_rate_limit, redeem_invite_token
    from src.dalton.settings import is_dalton_single_user_oss_mode

    if is_dalton_single_user_oss_mode():
        raise_invites_disabled_in_oss("单人模式下无需使用团队邀请")
    await enforce_invite_rate_limit(request, action="redeem")
    return await redeem_invite_token(
        token=body.token,
        username=body.username,
        password=body.password,
    )


# ---------------------------------------------------------------------------
# Team member roster & tier management (admin interactive web session only)
# ---------------------------------------------------------------------------

_MEMBERS_NO_STORE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
}

# Step 4g: internal members may choose "keep data" (transfer_to_admin, design §3.3 / §11.5).
INTERNAL_MEMBER_TRANSFER_ENABLED: bool = True


class MemberTierUpdateRequest(BaseModel):
    """Payload for ``PATCH /api/v1/dalton/members/{user_id}``."""

    model_config = ConfigDict(extra="forbid")

    tier: Literal["admin", "internal", "external"]


class MemberRemoveRequest(BaseModel):
    """Payload for ``POST /api/v1/dalton/members/{user_id}/remove``."""

    model_config = ConfigDict(extra="forbid")

    keep_data: bool
    # The mode the dialog showed; a mismatch with the mode computed under the
    # locks (the tier changed meanwhile) is refused with 409 removal_mode_changed.
    expected_mode: Literal["seal_external", "trash_30d", "transfer_to_admin"] | None = None


class MemberRestoreRequest(BaseModel):
    """Payload for ``POST /api/v1/dalton/members/{user_id}/restore``."""

    model_config = ConfigDict(extra="forbid")

    removal_id: str | None = None


def _as_utc_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return (
            value.replace(tzinfo=timezone.utc)
            if value.tzinfo is None
            else value.astimezone(timezone.utc)
        )
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return (
            parsed.replace(tzinfo=timezone.utc)
            if parsed.tzinfo is None
            else parsed.astimezone(timezone.utc)
        )
    return None


def _iso_timestamp(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = _as_utc_dt(value)
        return dt.isoformat() if dt is not None else value.isoformat()
    text = str(value).strip()
    return text or None


def _format_removed_member_row(row: Mapping[str, Any]) -> dict[str, Any]:
    uid = str(row.get("target_user_id") or "").strip()
    raw_name = row.get("name_snapshot")
    name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
    raw_email = row.get("email_snapshot")
    email = (
        raw_email.strip().lower()
        if isinstance(raw_email, str) and raw_email.strip()
        else None
    )
    raw_tier = str(row.get("previous_tier") or "external").strip().lower()
    previous_tier = raw_tier if raw_tier in ("admin", "internal", "external") else "external"
    mode = str(row.get("mode") or "").strip().lower()
    phase = str(row.get("phase") or "").strip().lower()
    purge_after_dt = _as_utc_dt(row.get("purge_after"))
    days_remaining: int | None = None
    if purge_after_dt is not None:
        if phase == "purging":
            days_remaining = 0
        else:
            now_dt = _as_utc_dt(row.get("db_now")) or datetime.now(timezone.utc)
            remaining_s = (purge_after_dt - now_dt).total_seconds()
            days_remaining = 0 if remaining_s <= 0 else math.ceil(remaining_s / 86400)
    return {
        "removal_id": str(row.get("removal_id") or ""),
        "user_id": uid,
        "name": name,
        "email": email,
        "display_name": name or email or uid,
        "previous_tier": previous_tier,
        "mode": mode,
        "phase": phase,
        "removed_at": _iso_timestamp(row.get("removed_at")),
        "purge_after": _iso_timestamp(row.get("purge_after")),
        "days_remaining": days_remaining,
    }


@router.get("/members")
@handle_api_exceptions("list dalton members", logger)
async def list_members_endpoint(
    admin_user_id: AdminSessionUserId,
) -> JSONResponse:
    """List team members with their role tier, grantor, updated_at, holder flag, and active removals."""
    _ = admin_user_id
    _require_dalton_enabled()
    from src.dalton.database import member_removals as member_removals_db
    from src.dalton.database import members as members_db

    members = await members_db.list_members_with_roles()
    active_removals = await member_removals_db.list_active_member_removals()
    removed_members = [
        _format_removed_member_row(row)
        for row in active_removals
        if isinstance(row, Mapping)
        and str(row.get("phase") or "").strip().lower()
        in member_removals_db.ACTIVE_BLOCKING_PHASE_SET
    ]
    return JSONResponse(
        status_code=200,
        content={
            "members": members,
            "removed_members": removed_members,
            "internal_transfer_enabled": INTERNAL_MEMBER_TRANSFER_ENABLED,
        },
        headers=_MEMBERS_NO_STORE_HEADERS,
    )


@router.patch("/members/{user_id}")
@handle_api_exceptions("update dalton member tier", logger)
async def update_member_tier_endpoint(
    user_id: str,
    body: MemberTierUpdateRequest,
    request: Request,
    admin_user_id: AdminSessionUserId,
) -> JSONResponse:
    """Update a member's tier with last-admin/holder protection, audit, and cache invalidation."""
    _require_dalton_enabled()
    from src.dalton.auth import roles as auth_roles
    from src.dalton.auth.sessions import account_advisory_lock_key, extract_client_ip
    from src.dalton.company_identity import is_company_system_user
    from src.dalton.database import member_removals as member_removals_db
    from src.dalton.database import members as members_db
    from src.dalton.database.team_model_catalog import acquire_catalog_shared_lock
    from src.server.database.pool import get_db_connection

    target_uid = str(user_id or "").strip()
    if not target_uid or is_company_system_user(target_uid):
        raise HTTPException(status_code=400, detail="无效的成员 ID")

    client_ip = extract_client_ip(request)
    async with get_db_connection() as conn:
        async with conn.transaction():
            # Follow the member-removal lock order (catalog shared -> target account
            # advisory lock -> role row locks) so concurrent removal/restore/purge
            # serializes cleanly and a tier update never resurrects a removed member.
            await conn.execute("SET LOCAL lock_timeout = '5s'")
            await acquire_catalog_shared_lock(conn)
            await conn.execute(
                "SELECT pg_advisory_xact_lock(%s)",
                (account_advisory_lock_key(target_uid),),
            )
            if await member_removals_db.has_active_member_removal(
                target_uid, conn=conn
            ):
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "member_removed",
                        "message": "该成员处于删除或封存流程中，请先恢复后再调整档位。",
                    },
                )

            existing = await members_db.get_member_with_role(target_uid, conn=conn)
            if existing is None:
                raise HTTPException(status_code=404, detail="成员不存在")

            try:
                updated_role = await auth_roles.set_user_role(
                    target_uid,
                    body.tier,
                    granted_by=admin_user_id,
                    conn=conn,
                )
            except auth_roles.LastAdminProtectedError as exc:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "last_admin",
                        "message": "至少需要保留一位管理员，请先将其他成员设为管理员后再调整。",
                    },
                ) from exc
            except auth_roles.CredentialHolderProtectedError as exc:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "credential_holder",
                        "message": "当前成员是团队凭据持有人，请先转移凭据持有人身份后再调整档位。",
                    },
                ) from exc

            await auth_roles.record_role_audit(
                target_user_id=target_uid,
                actor_user_id=admin_user_id,
                action="set_tier",
                previous_tier=updated_role.get("previous_tier"),
                new_tier=body.tier,
                client_ip=client_ip,
                conn=conn,
            )

            if body.tier == "external":
                await members_db.disable_user_cos_sharing(target_uid, conn=conn)

            updated_at = updated_role.get("updated_at")
            member_payload = {
                **existing,
                "tier": str(updated_role.get("tier") or body.tier),
                "granted_by": updated_role.get("granted_by"),
                "updated_at": (
                    updated_at.isoformat()
                    if hasattr(updated_at, "isoformat")
                    else (
                        str(updated_at)
                        if updated_at is not None
                        else existing.get("updated_at")
                    )
                ),
            }

    await auth_roles._notify_roles_changed(target_uid, publish=True)
    return JSONResponse(
        status_code=200,
        content={"member": member_payload},
        headers=_MEMBERS_NO_STORE_HEADERS,
    )


@router.post("/members/{user_id}/remove")
@handle_api_exceptions("remove dalton member", logger)
async def remove_member_endpoint(
    user_id: str,
    body: MemberRemoveRequest,
    request: Request,
    admin_user_id: AdminSessionUserId,
) -> JSONResponse:
    """Remove a team member via Phase 1 cutoff (external seal, transfer to admin, or 30-day trash)."""
    _require_dalton_enabled()
    from src.dalton.auth import roles as auth_roles
    from src.dalton.auth.sessions import extract_client_ip
    from src.dalton.company_identity import is_company_system_user
    from src.dalton.services import member_removal_phase1 as phase1_mod

    target_uid = str(user_id or "").strip()
    if not target_uid or is_company_system_user(target_uid):
        raise HTTPException(status_code=400, detail="无效的成员 ID")

    client_ip = extract_client_ip(request)
    try:
        removal_row = await phase1_mod.execute_member_removal_phase1(
            actor_user_id=admin_user_id,
            target_user_id=target_uid,
            keep_data=body.keep_data,
            client_ip=client_ip,
            allow_internal_transfer=INTERNAL_MEMBER_TRANSFER_ENABLED,
            expected_mode=body.expected_mode,
        )
    except auth_roles.SelfRemovalProtectedError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "self",
                "message": "当前登录账号需要由其他管理员操作删除。",
            },
        ) from exc
    except auth_roles.LastAdminProtectedError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "last_admin",
                "message": "团队至少保留一位管理员，请先将其他成员设为管理员后再删除。",
            },
        ) from exc
    except auth_roles.CredentialHolderProtectedError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "credential_holder",
                "message": "当前成员是团队凭据持有人，请先转移凭据持有人身份后再删除。",
            },
        ) from exc
    except phase1_mod.InternalTransferDisabledError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "internal_keep_unavailable",
                "message": "内部成员当前仅支持移入 30 天回收站。",
            },
        ) from exc
    except phase1_mod.RemovalModeChangedError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "removal_mode_changed",
                "message": "该成员的权限档位已变化，请刷新后重新确认删除方式。",
            },
        ) from exc
    except phase1_mod.HomeHandbackPendingError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "home_handback_pending",
                "message": (
                    "该成员云端 Home 里的部分文件还在等待复制回其电脑。"
                    "可选择移入 30 天回收站，或等文件复制回该电脑后再选择保留数据。"
                ),
            },
        ) from exc
    except HTTPException as exc:
        if exc.status_code == 403 and not isinstance(exc.detail, dict):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "admin_session_required",
                    "message": str(exc.detail or "Administrator privileges are required."),
                },
            ) from exc
        if exc.status_code == 404:
            raise HTTPException(status_code=404, detail="成员不存在") from exc
        if exc.status_code == 409 and "already removed" in str(exc.detail).lower():
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "already_removed",
                    "message": "该成员已处于删除或封存状态。",
                },
            ) from exc
        raise

    try:
        from src.dalton.services.member_removal_worker import MemberRemovalWorker

        MemberRemovalWorker.get_instance().wake()
    except Exception:
        pass

    return JSONResponse(
        status_code=200,
        content={"removed_member": _format_removed_member_row(removal_row)},
        headers=_MEMBERS_NO_STORE_HEADERS,
    )


@router.post("/members/{user_id}/restore")
@handle_api_exceptions("restore dalton member", logger)
async def restore_member_endpoint(
    user_id: str,
    request: Request,
    admin_user_id: AdminSessionUserId,
    body: MemberRestoreRequest | None = Body(default=None),
) -> JSONResponse:
    """Restore a member from the 30-day trash or unseal a sealed external member."""
    _require_dalton_enabled()
    from src.dalton.auth.sessions import extract_client_ip
    from src.dalton.company_identity import is_company_system_user
    from src.dalton.database import members as members_db
    from src.dalton.services import member_restore as restore_mod

    target_uid = str(user_id or "").strip()
    if not target_uid or is_company_system_user(target_uid):
        raise HTTPException(status_code=400, detail="无效的成员 ID")

    client_ip = extract_client_ip(request)
    raw_removal_id = (
        body.removal_id.strip()
        if body is not None and isinstance(body.removal_id, str)
        else ""
    )
    if not raw_removal_id:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "removal_id_required",
                "message": "请提供有效的删除记录编号（removal_id）。",
            },
        )
    try:
        expected_removal_id = str(uuid.UUID(raw_removal_id))
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "removal_id_required",
                "message": "请提供有效的删除记录编号（removal_id）。",
            },
        ) from exc
    try:
        restored_row = await restore_mod.restore_member(
            target_uid,
            admin_user_id,
            expected_removal_id=expected_removal_id,
            client_ip=client_ip,
        )
    except restore_mod.MemberRestoreConflictError as exc:
        if exc.reason == "expired":
            detail = {
                "code": "expired",
                "message": "该成员的 30 天回收站保留期已结束，即将清理。",
            }
        elif exc.reason in ("record_changed", "not_found"):
            detail = {
                "code": "record_changed",
                "message": "该成员的删除或封存记录已变化，请刷新后重试。",
            }
        else:
            detail = {
                "code": "not_restorable",
                "message": "该成员当前状态无法恢复。",
            }
        raise HTTPException(status_code=409, detail=detail) from exc
    except HTTPException as exc:
        if exc.status_code == 403 and not isinstance(exc.detail, dict):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "admin_session_required",
                    "message": str(exc.detail or "Administrator privileges are required."),
                },
            ) from exc
        raise

    member = await members_db.get_member_with_role(target_uid)
    if member is None:
        raw_name = restored_row.get("name_snapshot")
        name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
        raw_email = restored_row.get("email_snapshot")
        email = (
            raw_email.strip().lower()
            if isinstance(raw_email, str) and raw_email.strip()
            else None
        )
        raw_tier = str(restored_row.get("previous_tier") or "external").strip().lower()
        tier = raw_tier if raw_tier in ("admin", "internal", "external") else "external"
        member = {
            "user_id": target_uid,
            "name": name,
            "email": email,
            "display_name": name or email or target_uid,
            "tier": tier,
            "granted_by": admin_user_id,
            "updated_at": _iso_timestamp(
                restored_row.get("restored_at") or restored_row.get("updated_at")
            ),
            "is_credential_holder": False,
        }

    return JSONResponse(
        status_code=200,
        content={"member": member},
        headers=_MEMBERS_NO_STORE_HEADERS,
    )


# ---------------------------------------------------------------------------
# Feishu doc read scopes (DALTON-HOOK(feishu-docs)): admin-maintained whitelist
# of wiki spaces external members may read via the feishu_* agent tools.
# ---------------------------------------------------------------------------


class FeishuScopeEntry(BaseModel):
    """One whitelist entry; validation failures surface as HTTP 422 at the request boundary."""

    space_id: str = Field(min_length=1, max_length=200)
    name: str = Field(default="", max_length=200)

    @field_validator("space_id")
    @classmethod
    def _validate_space_id(cls, value: str) -> str:
        from src.dalton.database.feishu import normalize_space_id

        try:
            return normalize_space_id(value)
        except ValueError as exc:
            raise ValueError(
                "space_id 只允许字母、数字、下划线和连字符（去除首尾空白后不能为空）"
            ) from exc

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        return value.strip()


class FeishuReadScopesUpdateRequest(BaseModel):
    scopes: list[FeishuScopeEntry] = Field(max_length=200)


async def _require_feishu_admin(user_id: str | None) -> str:
    """Require an administrator (`dalton_user_roles`)."""
    require_capability(CapabilityId.FEISHU_DOCS)
    from src.dalton.access_tiers import is_admin_user

    uid = str(user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")
    if not await is_admin_user(uid):
        raise HTTPException(status_code=403, detail="仅管理员可管理飞书读取范围")
    return uid


@router.get(
    "/feishu/read-scopes",
    dependencies=[Depends(require_capability_dep(CapabilityId.FEISHU_DOCS))],
)
@handle_api_exceptions("list dalton feishu read scopes", logger)
async def list_feishu_read_scopes_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    from src.dalton.database.feishu import list_read_scopes

    await _require_feishu_admin(user_id)
    return {"scopes": await list_read_scopes()}


@router.put(
    "/feishu/read-scopes",
    dependencies=[Depends(require_capability_dep(CapabilityId.FEISHU_DOCS))],
)
@handle_api_exceptions("update dalton feishu read scopes", logger)
async def update_feishu_read_scopes_endpoint(
    body: FeishuReadScopesUpdateRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    from src.dalton.database.feishu import replace_read_scopes

    uid = await _require_feishu_admin(user_id)
    try:
        scopes = await replace_read_scopes(
            [entry.model_dump() for entry in body.scopes],
            added_by=uid,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"scopes": scopes}


@router.get(
    "/feishu/spaces",
    dependencies=[Depends(require_capability_dep(CapabilityId.FEISHU_DOCS))],
)
@handle_api_exceptions("list dalton feishu wiki spaces", logger)
async def list_feishu_spaces_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    from src.dalton.feishu import FeishuBridgeError, post_bridge_feishu

    await _require_feishu_admin(user_id)
    try:
        res = await post_bridge_feishu("wiki/nodes", {"space_id": ""})
    except FeishuBridgeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if res.get("ok") is not True:
        detail = str(res.get("error") or "feishu_error")
        raise HTTPException(status_code=502, detail=detail)
    return {"spaces": res.get("spaces") or []}

# ---------------------------------------------------------------------------
# Personal notify test push (DALTON-HOOK(notify-routes)): one short card to a
# target the requesting user already has configured, via the same bridge /notify
# path a settled automation uses.
# ---------------------------------------------------------------------------


class DaltonNotifyTestRequest(BaseModel):
    target: str = Field(min_length=1, max_length=200)


# notify-routes: the bot name is deployment-wide (the bridge's own Feishu app),
# so one process-local entry serves every user. A 10-minute TTL is acceptable
# in-process state under multi-worker: the value is read-only, has no
# consistency requirement, and a stale or divergent copy per worker only means
# an old name on the settings page for a few minutes.
_FEISHU_BOT_NAME_CACHE_TTL_S = 600.0
_feishu_bot_name_cache: tuple[float, str] | None = None


async def _resolve_feishu_bot_name() -> str | None:
    global _feishu_bot_name_cache
    cached = _feishu_bot_name_cache
    if cached is not None and time.monotonic() - cached[0] < _FEISHU_BOT_NAME_CACHE_TTL_S:
        return cached[1]

    from src.dalton.feishu import FeishuBridgeError, post_bridge_feishu

    try:
        res = await post_bridge_feishu("bot-info", {})
    except FeishuBridgeError as exc:
        logger.warning("Feishu bot info lookup failed: %s", type(exc).__name__)
        return None
    app_name = str(res.get("app_name") or "").strip() if isinstance(res, dict) else ""
    if not app_name:
        return None
    _feishu_bot_name_cache = (time.monotonic(), app_name)
    return app_name


@router.get(
    "/notify/feishu-bot",
    dependencies=[Depends(require_capability_dep(CapabilityId.CHANNEL_FEISHU))],
)
@handle_api_exceptions("get dalton notify feishu bot", logger)
async def dalton_notify_feishu_bot_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    require_capability(CapabilityId.CHANNEL_FEISHU)
    # notify-routes: the name exists for the Feishu group card; group discovery
    # is restricted to internal/admin members, so this matches it.
    await _require_notify_admin(user_id)
    app_name = await _resolve_feishu_bot_name()
    return {"ok": app_name is not None, "app_name": app_name}


async def _require_notify_admin(user_id: str | None) -> str:
    """Group push is available to internal and admin members (`get_user_tier`)."""
    _require_dalton_enabled()
    from src.dalton.access_tiers import is_internal_or_admin

    uid = str(user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")
    if not await is_internal_or_admin(uid):
        raise HTTPException(status_code=403, detail="外部成员不能使用飞书群推送")
    return uid


async def _require_notify_tier_admin(user_id: str | None) -> str:
    """Discord channel management is restricted to admin tier (`get_user_tier == 'admin'`)."""
    _require_dalton_enabled()
    from src.dalton.access_tiers import get_user_tier

    uid = str(user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")
    if await get_user_tier(uid) != "admin":
        raise HTTPException(status_code=403, detail="Only admins can verify Discord channels.")
    return uid


@router.get(
    "/notify/feishu-groups",
    dependencies=[Depends(require_capability_dep(CapabilityId.CHANNEL_FEISHU))],
)
@handle_api_exceptions("get dalton notify feishu groups", logger)
async def dalton_notify_feishu_groups_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    require_capability(CapabilityId.CHANNEL_FEISHU)
    await _require_notify_admin(user_id)
    from src.dalton.notify.groups import FeishuGroupsUnavailable, discover_feishu_notify_groups

    try:
        groups = await discover_feishu_notify_groups()
    except FeishuGroupsUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True, "groups": groups}


class DaltonDiscordChannelVerifyRequest(BaseModel):
    channel_id: str = Field(min_length=1, max_length=64)


@router.post(
    "/notify/discord-channels/verify",
    dependencies=[Depends(require_capability_dep(CapabilityId.CHANNEL_DISCORD))],
)
@handle_api_exceptions("verify dalton notify discord channel", logger)
async def dalton_notify_discord_channel_verify_endpoint(
    body: DaltonDiscordChannelVerifyRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    require_capability(CapabilityId.CHANNEL_DISCORD)
    await _require_notify_tier_admin(user_id)
    from src.dalton.database import data_task_notifications as dtn_db

    cleaned_id = body.channel_id.strip()
    if not dtn_db.is_valid_discord_channel_snowflake(cleaned_id):
        raise HTTPException(
            status_code=422,
            detail="Discord channel ID must be a 17-20 digit snowflake below 2^64.",
        )

    ok, err, channel_name = await dtn_db.lookup_discord_guild_text_channel(cleaned_id)
    if not ok:
        return {
            "ok": False,
            "verified": False,
            "reason": "verification_failed",
            "channel_id": cleaned_id,
            "channel_name": None,
            "detail": err or "Discord channel target must be a guild text channel.",
        }

    from src.dalton.deployment_credentials import get_credential_group

    discord_group = get_credential_group("discord_bot")
    token = discord_group.values.get("DALTON_DISCORD_BOT_TOKEN", "").strip()
    if not token:
        return {
            "ok": True,
            "verified": False,
            "reason": "no_token",
            "channel_id": cleaned_id,
            "channel_name": None,
            "detail": None,
        }

    return {
        "ok": True,
        "verified": True,
        "reason": None,
        "channel_id": cleaned_id,
        "channel_name": channel_name,
        "detail": None,
    }


class ReportDeliveryConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str = Field(..., description="'create' or 'update'")
    automation_id: str | None = Field(default=None)
    name: str | None = Field(default=None)
    instruction: str | None = Field(default=None)
    report_profile: dict[str, Any]
    expected_config_version: int | None = Field(default=None)


def _allowed_same_origin_set_for_confirm(http_request: Request) -> set[str]:
    from src.dalton.auth.tokens import _allowed_cookie_origins, _normalize_origin

    allowed = set(_allowed_cookie_origins(http_request))
    url = getattr(http_request, "url", None)
    if url is not None:
        scheme = getattr(url, "scheme", None)
        netloc = getattr(url, "netloc", None)
        if scheme and netloc:
            norm = _normalize_origin(f"{scheme}://{netloc}")
            if norm:
                allowed.add(norm)
    return allowed


def _require_web_session_for_report_delivery_confirm(
    principal: Any, http_request: Request
) -> None:
    from src.dalton.auth.tokens import _normalize_origin
    from src.dalton.services.report_delivery import check_verifiable_web_login_session

    ok_session, reason = check_verifiable_web_login_session(principal, http_request)
    if not ok_session:
        raise HTTPException(
            status_code=403,
            detail=reason or "仅允许可验证的网页登录会话签发或预检定时报告外发确认凭据。",
        )
    sec_fetch_site = str(http_request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site != "same-origin":
        raise HTTPException(
            status_code=403,
            detail="仅允许同源浏览器请求（Sec-Fetch-Site: same-origin）签发或预检定时报告外发确认凭据。",
        )
    raw_origin = str(http_request.headers.get("origin") or "").strip()
    norm_origin = _normalize_origin(raw_origin) if raw_origin else None
    allowed_origins = _allowed_same_origin_set_for_confirm(http_request)
    if not norm_origin or norm_origin not in allowed_origins:
        raise HTTPException(
            status_code=403,
            detail="缺少有效本站 Origin 请求头，拒绝签发或预检定时报告外发确认凭据。",
        )


async def _load_automation_view_for_confirm_request(
    *,
    actor_user_id: str,
    body: ReportDeliveryConfirmRequest,
) -> tuple[str, dict[str, Any]]:
    from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
    from src.dalton.services.report_delivery import (
        ReportDeliveryError,
        _load_automation_for_actor,
        get_user_tier,
    )
    from src.server.database import automation as auto_db

    act = str(body.action or "").strip().lower()
    if act not in ("create", "update"):
        raise ReportDeliveryError(f"不支持的 action={body.action!r}，仅支持 create / update。", code="invalid_request")
    if act == "create":
        return (
            "create",
            {
                "user_id": actor_user_id,
                "name": str(body.name or "").strip() or "新定时任务",
                "instruction": str(body.instruction or ""),
                "metadata": {},
            },
        )

    aid = str(body.automation_id or "").strip()
    if not aid:
        raise ReportDeliveryError("更新任务确认必须提供 automation_id。", code="invalid_request")
    existing = await auto_db.get_automation(aid, actor_user_id)
    if existing is None:
        existing = await auto_db.get_automation(aid, COMPANY_SYSTEM_USER_ID)
    if existing is None:
        tier = await get_user_tier(actor_user_id)
        existing = await _load_automation_for_actor(aid, actor_user_id, tier)
    target_view = dict(existing)
    if body.name is not None and str(body.name).strip():
        target_view["name"] = str(body.name).strip()
    if body.instruction is not None:
        target_view["instruction"] = body.instruction
    return "update", target_view


@router.post(
    "/report-delivery/precheck",
    dependencies=[Depends(require_capability_dep(CapabilityId.CHANNEL_GATEWAY))],
)
@handle_api_exceptions("precheck report delivery confirmation", logger)
async def report_delivery_precheck_endpoint(
    body: ReportDeliveryConfirmRequest,
    principal: CurrentPrincipal,
    http_request: Request,
) -> dict[str, Any]:
    _require_dalton_enabled()
    require_capability(CapabilityId.CHANNEL_GATEWAY)
    _require_web_session_for_report_delivery_confirm(principal, http_request)
    from src.dalton.services.report_delivery import (
        ReportDeliveryError,
        precheck_report_profile_change,
    )
    from src.server.app.automations import _report_delivery_http_error

    try:
        act, target_view = await _load_automation_view_for_confirm_request(
            actor_user_id=principal.user_id,
            body=body,
        )
        precheck = await precheck_report_profile_change(
            principal.user_id,
            target_view,
            body.report_profile,
            via_rest=True,
            action=act,
        )
    except ReportDeliveryError as exc:
        raise _report_delivery_http_error(exc) from None

    return {
        "needs_confirmation": precheck.needs_confirmation,
        "action": act,
        "automation_id": precheck.automation_id if act == "update" else None,
        "automation_name": precheck.automation_name,
        "config_version": precheck.config_version if act == "update" else None,
        "profile": precheck.profile,
        "report_targets": precheck.report_targets,
        "text_targets": precheck.text_targets,
        "failure_targets": precheck.failure_targets,
        "group_targets": precheck.group_targets,
        "non_caller_dm_targets": precheck.non_caller_dm_targets,
        "target_labels": precheck.target_labels,
    }


@router.post(
    "/report-delivery/confirmations",
    dependencies=[Depends(require_capability_dep(CapabilityId.CHANNEL_GATEWAY))],
)
@handle_api_exceptions("issue report delivery confirmation", logger)
async def issue_report_delivery_confirmation_endpoint(
    body: ReportDeliveryConfirmRequest,
    principal: CurrentPrincipal,
    http_request: Request,
) -> dict[str, Any]:
    _require_dalton_enabled()
    require_capability(CapabilityId.CHANNEL_GATEWAY)
    _require_web_session_for_report_delivery_confirm(principal, http_request)
    from src.dalton.services.report_delivery import (
        ReportDeliveryError,
        issue_report_delivery_confirmation,
        precheck_report_profile_change,
    )
    from src.server.app.automations import _report_delivery_http_error

    try:
        act, target_view = await _load_automation_view_for_confirm_request(
            actor_user_id=principal.user_id,
            body=body,
        )
        precheck = await precheck_report_profile_change(
            principal.user_id,
            target_view,
            body.report_profile,
            via_rest=True,
            action=act,
        )
        if (
            act == "update"
            and body.expected_config_version is not None
            and precheck.config_version is not None
            and body.expected_config_version != precheck.config_version
        ):
            raise ReportDeliveryError(
                "确认期间任务配置版本已变更，请刷新后重新确认。",
                code="conflict",
            )
        if not precheck.needs_confirmation:
            return {
                "needs_confirmation": False,
                "confirmation_token": None,
                "expires_at": None,
                "action": act,
                "automation_id": precheck.automation_id if act == "update" else None,
                "automation_name": precheck.automation_name,
                "config_version": precheck.config_version if act == "update" else None,
                "profile": precheck.profile,
                "report_targets": precheck.report_targets,
                "text_targets": precheck.text_targets,
                "failure_targets": precheck.failure_targets,
                "target_labels": precheck.target_labels,
            }
        issued = await issue_report_delivery_confirmation(
            actor_user_id=principal.user_id,
            action=act,
            automation_id=precheck.automation_id if act == "update" else None,
            config_version=precheck.config_version if act == "update" else None,
            profile=str(precheck.profile or ""),
            report_targets=precheck.report_targets,
            text_targets=precheck.text_targets,
            failure_targets=precheck.failure_targets,
        )
    except ReportDeliveryError as exc:
        raise _report_delivery_http_error(exc) from None

    return {
        "needs_confirmation": True,
        "confirmation_id": issued["confirmation_id"],
        "confirmation_token": issued["confirmation_token"],
        "expires_at": issued["expires_at"],
        "action": act,
        "automation_id": precheck.automation_id if act == "update" else None,
        "automation_name": precheck.automation_name,
        "config_version": precheck.config_version if act == "update" else None,
        "profile": precheck.profile,
        "report_targets": precheck.report_targets,
        "text_targets": precheck.text_targets,
        "failure_targets": precheck.failure_targets,
        "target_labels": precheck.target_labels,
    }


class CompanyAutomationNotifyUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    notify_enabled: bool | None = None
    notify_routes: list[str] | None = None
    expected_config_version: int | None = None


@router.patch(
    "/company-automations/{automation_id}/notify",
    dependencies=[Depends(require_capability_dep(CapabilityId.CHANNEL_GATEWAY))],
)
@handle_api_exceptions("update company automation notify", logger)
async def update_company_automation_notify_endpoint(
    automation_id: str,
    body: CompanyAutomationNotifyUpdateRequest,
    principal: CurrentPrincipal,
) -> dict[str, Any]:
    require_capability(CapabilityId.CHANNEL_GATEWAY)
    from src.dalton.services.company_automations import (
        update_company_automation_notify,
    )

    return await update_company_automation_notify(
        principal,
        automation_id,
        notify_enabled=body.notify_enabled,
        notify_routes=body.notify_routes,
        expected_config_version=body.expected_config_version,
    )


@router.post(
    "/notify/test",
    dependencies=[Depends(require_capability_dep(CapabilityId.CHANNEL_GATEWAY))],
)
@handle_api_exceptions("send dalton notify test", logger)
async def dalton_notify_test_endpoint(
    body: DaltonNotifyTestRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    require_capability(CapabilityId.CHANNEL_GATEWAY)
    from src.dalton.notify.dispatch import send_dalton_notify_test

    return await send_dalton_notify_test(user_id, body.target)


_OPS_NOTIFY_NO_STORE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
}


class OpsNotifyTargetsUpdateRequest(BaseModel):
    """Payload for ``PUT /api/v1/dalton/ops-notify-targets``."""

    model_config = ConfigDict(extra="forbid")

    expected_revision: int | None = None
    targets: list[str]


class OpsNotifyTargetTestRequest(BaseModel):
    """Payload for ``POST /api/v1/dalton/ops-notify-targets/test``."""

    model_config = ConfigDict(extra="forbid")

    target: str = Field(..., min_length=1, max_length=320)


def _ops_notify_error_response(exc: Exception) -> JSONResponse | None:
    from src.dalton.deployment_credentials.store import (
        DeploymentSettingConflictError,
        DeploymentSettingEncryptionUnavailableError,
        DeploymentSettingValidationError,
    )

    if isinstance(exc, DeploymentSettingValidationError):
        return JSONResponse(
            status_code=422,
            content={"code": "validation_error", "errors": exc.errors},
            headers=_OPS_NOTIFY_NO_STORE_HEADERS,
        )
    if isinstance(exc, DeploymentSettingConflictError):
        payload: dict[str, Any] = {"code": exc.code}
        if exc.setting_name is not None:
            payload["setting_name"] = exc.setting_name
        if exc.current_revision is not None:
            payload["current_revision"] = exc.current_revision
        return JSONResponse(
            status_code=409,
            content=payload,
            headers=_OPS_NOTIFY_NO_STORE_HEADERS,
        )
    if isinstance(exc, DeploymentSettingEncryptionUnavailableError):
        return JSONResponse(
            status_code=503,
            content={"code": exc.code},
            headers=_OPS_NOTIFY_NO_STORE_HEADERS,
        )
    return None


class UnderwritingMandateUpdateRequest(BaseModel):
    """Payload for ``PUT /api/v1/dalton/mandate``: the full team set; ``null`` means the ``dalton.yaml`` default."""

    model_config = ConfigDict(extra="forbid")

    expected_revision: int | None = None
    long_hurdle_annual: float | None = Field(default=None, ge=0, le=1)
    short_hurdle_annual: float | None = Field(default=None, ge=0, le=1)
    min_total_return: float | None = Field(default=None, ge=0, le=1)
    max_adverse_move_act_now: float | None = Field(default=None, ge=0, le=1)
    max_entry_distance: float | None = Field(default=None, ge=0, le=1)
    call_hurdle_annual: float | None = Field(default=None, ge=0, le=1)
    anchor_stale_days: int | None = Field(default=None, ge=1, le=365)
    anchor_stale_move: float | None = Field(default=None, ge=0, le=1)


@router.get("/mandate")
@handle_api_exceptions("get underwriting mandate", logger)
async def get_underwriting_mandate_endpoint(user_id: CurrentUserId) -> JSONResponse:
    """Odds hurdles for the settings page: ``dalton.yaml`` defaults, the team set and, for an
    external member, their own set. Every member reads; ``viewer_tier`` tells the page who edits."""
    _require_dalton_enabled()
    from src.config.encryption import encryption_configured
    from src.dalton.access_tiers import classify_owner_tier
    from src.dalton.mandate import (
        UNDERWRITING_MANDATE_SETTING_KEY,
        mandate_with_overrides,
        read_mandate_overrides,
        user_mandate_setting_key,
    )
    from src.dalton.settings import get_dalton_mandate_settings

    viewer_tier = await classify_owner_tier(user_id)
    snapshot = await read_mandate_overrides(UNDERWRITING_MANDATE_SETTING_KEY)
    effective = mandate_with_overrides(snapshot.overrides)
    own: dict[str, Any] | None = None
    if viewer_tier == "external":
        own_snapshot = await read_mandate_overrides(user_mandate_setting_key(user_id))
        own = {
            "overrides": own_snapshot.overrides,
            "effective": mandate_with_overrides(
                {**snapshot.overrides, **own_snapshot.overrides}
            ).model_dump(),
            "updated_at": (
                own_snapshot.updated_at.isoformat() if own_snapshot.updated_at else None
            ),
        }
    return JSONResponse(
        status_code=200,
        content={
            "revision": snapshot.revision,
            "defaults": get_dalton_mandate_settings().model_dump(),
            "overrides": snapshot.overrides,
            "effective": effective.model_dump(),
            "updated_at": snapshot.updated_at.isoformat() if snapshot.updated_at else None,
            "encryption_configured": encryption_configured(),
            "viewer_user_id": user_id,
            "viewer_tier": viewer_tier,
            "own": own,
        },
        headers=_OPS_NOTIFY_NO_STORE_HEADERS,
    )


@router.put("/mandate")
@handle_api_exceptions("update underwriting mandate", logger)
async def put_underwriting_mandate_endpoint(
    request: Request,
    body: UnderwritingMandateUpdateRequest,
    user_id: AdminSessionUserId,
) -> JSONResponse:
    """Replace the team odds hurdles (versioned and audited); saved theses keep their snapshot."""
    _require_dalton_enabled()
    from src.dalton.auth.sessions import extract_client_ip
    from src.dalton.mandate import write_team_mandate

    try:
        result = await write_team_mandate(
            body.model_dump(exclude={"expected_revision"}),
            expected_revision=body.expected_revision,
            actor_user_id=user_id,
            client_ip=extract_client_ip(request),
        )
    except Exception as exc:
        err_resp = _ops_notify_error_response(exc)
        if err_resp is not None:
            return err_resp
        raise
    return JSONResponse(
        status_code=200,
        content={
            "revision": result.revision,
            "changed": result.changed,
            "overrides": result.overrides,
        },
        headers=_OPS_NOTIFY_NO_STORE_HEADERS,
    )


@router.put("/mandate/users/{member_id}")
@handle_api_exceptions("update member underwriting mandate", logger)
async def put_member_mandate_endpoint(
    request: Request,
    member_id: str,
    body: UnderwritingMandateUpdateRequest,
    user_id: SessionUserId,
) -> JSONResponse:
    """Replace an external member's own odds hurdles (all ``null`` = follow the team set again).

    The external member writes their own set; an administrator may write it for them.
    Anyone else gets 403.
    """
    _require_dalton_enabled()
    from src.dalton.access_tiers import classify_owner_tier
    from src.dalton.auth.sessions import extract_client_ip
    from src.dalton.mandate import write_user_mandate

    target = str(member_id or "").strip()
    # Strict: a failed role lookup reads "unknown" and is refused, never taken as external.
    caller_tier = await classify_owner_tier(user_id)
    if not (
        (target == user_id and caller_tier == "external")
        or (caller_tier == "admin" and await classify_owner_tier(target) == "external")
    ):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "mandate_owner_required",
                "message": "Only the external member or an administrator can change this set.",
            },
        )
    try:
        result = await write_user_mandate(
            target,
            body.model_dump(exclude={"expected_revision"}),
            expected_revision=body.expected_revision,
            actor_user_id=user_id,
            client_ip=extract_client_ip(request),
        )
    except Exception as exc:
        err_resp = _ops_notify_error_response(exc)
        if err_resp is not None:
            return err_resp
        raise
    return JSONResponse(
        status_code=200,
        content={
            "revision": result.revision,
            "changed": result.changed,
            "overrides": result.overrides,
        },
        headers=_OPS_NOTIFY_NO_STORE_HEADERS,
    )


@router.get(
    "/ops-notify-targets",
    dependencies=[Depends(require_capability_dep(CapabilityId.CHANNEL_GATEWAY))],
)
@handle_api_exceptions("get ops notify targets", logger)
async def get_ops_notify_targets_endpoint(
    user_id: AdminSessionUserId,
) -> JSONResponse:
    """Return global ops notify targets, revision, and registered chat/DM candidates."""
    _require_dalton_enabled()
    require_capability(CapabilityId.CHANNEL_GATEWAY)
    from src.dalton.ops_notify_targets import (
        MAX_OPS_NOTIFY_TARGETS,
        list_ops_notify_target_candidates,
        read_ops_notify_targets,
    )
    from src.config.encryption import encryption_configured

    snapshot = await read_ops_notify_targets()
    candidates = await list_ops_notify_target_candidates(user_id)
    return JSONResponse(
        status_code=200,
        content={
            "revision": snapshot.revision,
            "configured": snapshot.configured,
            "targets": list(snapshot.targets),
            "updated_at": snapshot.updated_at.isoformat() if snapshot.updated_at else None,
            "encryption_configured": encryption_configured(),
            "max_targets": MAX_OPS_NOTIFY_TARGETS,
            "candidates": candidates,
        },
        headers=_OPS_NOTIFY_NO_STORE_HEADERS,
    )


@router.put(
    "/ops-notify-targets",
    dependencies=[Depends(require_capability_dep(CapabilityId.CHANNEL_GATEWAY))],
)
@handle_api_exceptions("update ops notify targets", logger)
async def put_ops_notify_targets_endpoint(
    request: Request,
    body: OpsNotifyTargetsUpdateRequest,
    user_id: AdminSessionUserId,
) -> JSONResponse:
    """Atomically save or clear global ops notify targets with optimistic locking."""
    _require_dalton_enabled()
    require_capability(CapabilityId.CHANNEL_GATEWAY)
    from src.dalton.auth.sessions import extract_client_ip
    from src.dalton.ops_notify_targets import write_ops_notify_targets

    try:
        result = await write_ops_notify_targets(
            body.targets,
            expected_revision=body.expected_revision,
            actor_user_id=user_id,
            client_ip=extract_client_ip(request),
        )
    except Exception as exc:
        err_resp = _ops_notify_error_response(exc)
        if err_resp is not None:
            return err_resp
        raise

    return JSONResponse(
        status_code=200,
        content={
            "revision": result.revision,
            "changed": result.changed,
            "configured": result.configured,
            "targets": list(result.targets),
        },
        headers=_OPS_NOTIFY_NO_STORE_HEADERS,
    )


@router.post(
    "/ops-notify-targets/test",
    dependencies=[Depends(require_capability_dep(CapabilityId.CHANNEL_GATEWAY))],
)
@handle_api_exceptions("test ops notify target", logger)
async def test_ops_notify_target_endpoint(
    body: OpsNotifyTargetTestRequest,
    user_id: AdminSessionUserId,
) -> JSONResponse:
    """Send a plain-text test ops notification to one target via the channel gateway."""
    _ = user_id
    _require_dalton_enabled()
    require_capability(CapabilityId.CHANNEL_GATEWAY)
    from src.dalton.ops_notify_targets import send_ops_notify_target_test

    try:
        res = await send_ops_notify_target_test(body.target)
    except Exception as exc:
        err_resp = _ops_notify_error_response(exc)
        if err_resp is not None:
            return err_resp
        raise

    return JSONResponse(
        status_code=200,
        content=res,
        headers=_OPS_NOTIFY_NO_STORE_HEADERS,
    )


@router.get("/admin/diagnostics/redis")
@handle_api_exceptions("get redis diagnostics", logger)
async def get_admin_redis_diagnostics_endpoint(
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _require_dalton_enabled()
    from src.dalton.auth_guards import require_admin_member
    from src.dalton.observability.redis_diagnostics import aggregate_redis_diagnostics

    await require_admin_member(user_id)
    return aggregate_redis_diagnostics(include_live_worker=False)


@router.get("/search")
@handle_api_exceptions("global search", logger)
async def global_search_endpoint(
    user_id: CurrentUserId,
    q: str = Query(default=""),
    limit: int = Query(default=20, ge=1, le=50),
    workspace_id: str | None = Query(default=None),
    include_content: bool = Query(default=True),
) -> dict[str, Any]:
    # Known limitation: when object storage is enabled for workspace_files,
    # file content is stored in external blobs rather than workspace_files.content_text
    # (which is NULL in Postgres). In that case workspace_files are matched by
    # file_name and file_path only.
    _require_dalton_enabled()
    cleaned_q = (q or "").strip()
    if len(cleaned_q) < 2:
        raise HTTPException(
            status_code=422,
            detail="Search query 'q' must be at least 2 characters after trimming whitespace.",
        )
    from src.dalton.database.search import global_search, parse_optional_uuid

    try:
        canonical_workspace_id = parse_optional_uuid(workspace_id)
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail="Query parameter 'workspace_id' must be a valid UUID.",
        ) from None

    return await global_search(
        user_id,
        cleaned_q,
        limit=limit,
        workspace_id=canonical_workspace_id,
        include_content=include_content,
    )


from src.dalton.app.channels_router import channels_router  # noqa: E402
from src.dalton.app.automation_notifications_router import (  # noqa: E402
    automation_notifications_router,
)
from src.dalton.app.data_task_notifications_router import (  # noqa: E402
    data_task_notifications_router,
)
from src.dalton.app.internal_llm_router import internal_llm_router  # noqa: E402
from src.dalton.app.internal_model_availability_router import (  # noqa: E402
    internal_model_availability_router,
)
from src.dalton.app.internal_usage_router import internal_usage_router  # noqa: E402

router.include_router(channels_router)
router.include_router(data_task_notifications_router)
router.include_router(automation_notifications_router)
router.include_router(internal_llm_router)
router.include_router(internal_model_availability_router)
router.include_router(internal_usage_router)





