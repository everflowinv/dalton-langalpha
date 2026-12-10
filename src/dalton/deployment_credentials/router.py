"""Administrator REST router for deployment-level integration credentials (§3.1, §3.2).

Mounts ``GET /api/v1/dalton/deployment-settings``,
``PUT /api/v1/dalton/deployment-settings``, and
``POST /api/v1/dalton/deployment-settings/test`` behind ``AdminSessionUserId``
and a custom ``APIRoute`` class that strips raw request inputs from all
422 / 4xx / 5xx responses so submitted secrets never echo back in error bodies
or logs.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Coroutine, Mapping
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field

from src.dalton.auth.sessions import extract_client_ip
from src.dalton.deployment_credentials import catalog as dc_catalog
from src.dalton.deployment_credentials.auth import AdminSessionUserId
from src.dalton.deployment_credentials.catalog import (
    MAX_FIRECRAWL_WEB_POOL_SIZE,
    PLUGIN_MARKETPLACE_URL_KEY,
    DaltonDeploymentFieldSpec,
    get_field_specs,
    serialize_field_owner,
)
from src.dalton.deployment_credentials.probes import ProbeTarget, run_credential_probe
from src.dalton.deployment_credentials.redirect_uri import google_redirect_uri_eligible
from src.dalton.deployment_credentials.snapshot import (
    CredentialSource,
    get_applied_revision,
    locked_env_key_for_group,
    resolve_credential_group_state,
    resolve_firecrawl_key_pool,
)
from src.dalton.deployment_credentials.store import (
    DeploymentSettingCatalogUnavailableError,
    DeploymentSettingConflictError,
    DeploymentSettingEncryptionUnavailableError,
    DeploymentSettingValidationError,
    _build_merged_env_for_validation,
    compute_required_cloud_providers,
    read_existing_cloud_computer_counts,
    read_settings_snapshot_detailed,
    validate_marketplace_url,
    write_settings,
)
from src.dalton.deployment_credentials.worker_status import aggregate_worker_applied_state
from src.dalton.embeddings.config import DEFAULT_EVERFLOW_PROVIDER
from src.dalton.integrations.constants import (
    build_feishu_integration_events_url,
    build_integration_redirect_uri,
)
from src.dalton.profile import DeploymentProfile, resolve_profile
from src.dalton.settings import (
    get_dalton_public_app_url,
    get_default_brand_name,
    get_profile_dalton_config,
    is_dalton_enabled,
    resolve_runtime_boolean_setting,
)
from src.dalton.web_search_spec import resolve_deployment_search_routing
from src.config.encryption import encryption_configured
from src.server.services.setup_settings import apply as setup_apply
from src.server.services.setup_settings import environment as setup_env

logger = logging.getLogger(__name__)

_NO_STORE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
}


def _require_dalton_enabled() -> None:
    if not is_dalton_enabled():
        raise HTTPException(status_code=404, detail={"code": "dalton_disabled"})


_REQUEST_MODEL_FIELDS: frozenset[str] = frozenset(
    {
        "expected_revision",
        "values",
        "capability_drafts",
        "key_pools",
        "confirm_url_rebind",
        "confirm_cloud_key_rotation",
        "target",
        "slot",
        "overrides",
    }
)


def _sanitize_request_validation_error(exc: RequestValidationError) -> list[dict[str, str]]:
    """Convert Pydantic/FastAPI validation errors to enum reasons with allowlisted field names only."""
    allowed_names = (
        {
            spec.name
            for spec in get_field_specs(
                profile=resolve_profile(),
                include_inactive_llm=True,
            )
        }
        | _REQUEST_MODEL_FIELDS
    )
    sanitized: list[dict[str, str]] = []
    for err in exc.errors():
        loc = err.get("loc") or ()
        err_type = str(err.get("type") or "")
        if not loc or loc == ("body",):
            setting_name = "_body"
        else:
            last = loc[-1]
            if isinstance(last, int) and not isinstance(last, bool):
                setting_name = "_body"
            else:
                if len(loc) >= 3 and str(loc[1]) in ("values", "capability_drafts"):
                    candidate = str(loc[2])
                else:
                    candidate = str(last)
                setting_name = candidate if candidate in allowed_names else "_unknown"

        if err_type == "extra_forbidden":
            reason = "unknown_setting"
        elif "too_long" in err_type or "max_length" in err_type:
            reason = "value_too_long"
        else:
            reason = "non_printable"
        sanitized.append({"setting_name": setting_name, "reason": reason})

    if not sanitized:
        sanitized.append({"setting_name": "_body", "reason": "non_printable"})
    return sanitized


class RedactedDeploymentSettingsRoute(APIRoute):
    """Route handler wrapper guaranteeing redacted JSON error payloads on all failures."""

    def get_route_handler(
        self,
    ) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original_route_handler = super().get_route_handler()

        async def _handled(request: Request) -> Response:
            try:
                return await original_route_handler(request)
            except RequestValidationError as exc:
                return JSONResponse(
                    status_code=422,
                    content={
                        "code": "validation_error",
                        "errors": _sanitize_request_validation_error(exc),
                    },
                    headers=_NO_STORE_HEADERS,
                )
            except DeploymentSettingValidationError as exc:
                return JSONResponse(
                    status_code=422,
                    content={
                        "code": "validation_error",
                        "errors": exc.errors,
                    },
                    headers=_NO_STORE_HEADERS,
                )
            except DeploymentSettingConflictError as exc:
                payload: dict[str, Any] = {"code": exc.code}
                if exc.setting_name is not None:
                    payload["setting_name"] = exc.setting_name
                if exc.current_revision is not None:
                    payload["current_revision"] = exc.current_revision
                if exc.affected_computers is not None:
                    payload["affected_computers"] = exc.affected_computers
                return JSONResponse(
                    status_code=409,
                    content=payload,
                    headers=_NO_STORE_HEADERS,
                )
            except (
                DeploymentSettingEncryptionUnavailableError,
                DeploymentSettingCatalogUnavailableError,
            ) as exc:
                return JSONResponse(
                    status_code=503,
                    content={"code": exc.code},
                    headers=_NO_STORE_HEADERS,
                )
            except HTTPException:
                raise
            except Exception as exc:
                logger.error(
                    "Deployment settings request failed (%s)",
                    type(exc).__name__,
                )
                return JSONResponse(
                    status_code=500,
                    content={"code": "internal_error"},
                    headers=_NO_STORE_HEADERS,
                )

        return _handled


class DeploymentSettingsUpdateRequest(BaseModel):
    """Payload for ``PUT /api/v1/dalton/deployment-settings``."""

    model_config = ConfigDict(extra="forbid")

    expected_revision: int | None = None
    values: dict[str, Any] = Field(default_factory=dict)
    key_pools: dict[str, Any] | None = None
    confirm_url_rebind: bool = False
    confirm_cloud_key_rotation: bool = False


class DeploymentSettingsTestRequest(BaseModel):
    """Payload for ``POST /api/v1/dalton/deployment-settings/test``."""

    model_config = ConfigDict(extra="forbid")

    target: ProbeTarget
    values: dict[str, Any] = Field(default_factory=dict)
    capability_drafts: dict[str, bool] = Field(default_factory=dict)
    expected_revision: int | None = None
    slot: int | None = None
    confirm_url_rebind: bool = False


class ResearchSourceAccessUpdateRequest(BaseModel):
    """Payload for ``PUT /api/v1/dalton/deployment-settings/research-sources``."""

    model_config = ConfigDict(extra="forbid")

    expected_revision: int | None = None
    overrides: dict[str, bool | None] = Field(default_factory=dict)


router = APIRouter(
    prefix="/api/v1/dalton/deployment-settings",
    tags=["Dalton Deployment Credentials"],
    dependencies=[Depends(_require_dalton_enabled)],
    route_class=RedactedDeploymentSettingsRoute,
)


def _resolve_field_view(
    spec: DaltonDeploymentFieldSpec,
    *,
    revision: int,
    saved_rows: Mapping[str, str],
    updated_at_map: Mapping[str, datetime],
    profile: DeploymentProfile,
    owner_enabled: bool = True,
) -> dict[str, Any]:
    """Build the redacted API view for one deployment setting field."""
    at_start = setup_env._snapshot()

    if spec.input_kind == "secret_list" and spec.credential_group == "firecrawl_keys":
        pool = resolve_firecrawl_key_pool(
            saved_rows_override=saved_rows,
            revision_override=revision,
        )
        locked_key = (
            locked_env_key_for_group("firecrawl_keys", at_start)
            if pool.source == "env"
            else None
        )
        ts = None
        if pool.source == "saved":
            pool_ts = [
                updated_at_map[k]
                for k in pool.slot_keys
                if isinstance(updated_at_map.get(k), datetime)
            ]
            if pool_ts:
                ts = max(pool_ts)
        entry: dict[str, Any] = {
            "name": spec.name,
            "section": spec.section,
            "label_zh": spec.label_zh,
            "label_en": spec.label_en,
            "secret": spec.secret,
            "credential_group": spec.credential_group,
            "pair_with": spec.pair_with,
            "input_kind": spec.input_kind,
            "requires_restart": spec.requires_restart,
            "test_kind": spec.test_kind,
            "owner": serialize_field_owner(spec.owner),
            "owner_enabled": owner_enabled,
            "configured": pool.slot_count > 0,
            "source": pool.source,
            "readonly": pool.readonly,
            "updated_at": ts.isoformat() if isinstance(ts, datetime) else None,
            "slot_count": pool.slot_count,
            "slots": [
                {"slot": idx, "key": slot_key, "configured": True, "revision": revision}
                for idx, slot_key in enumerate(pool.slot_keys, start=1)
            ],
            "max_web_slots": MAX_FIRECRAWL_WEB_POOL_SIZE,
            "env_exceeds_web_limit": pool.env_exceeds_web_limit,
            "pool_warning": pool.warning,
        }
        if locked_key is not None:
            entry["locked_by_env_key"] = locked_key
        return entry

    source: CredentialSource
    locked_key = None
    effective_val: str | None = None
    if spec.credential_group:
        group_state = resolve_credential_group_state(
            spec.credential_group,
            at_start=at_start,
            saved_rows=saved_rows,
            revision=revision,
        )
        source = group_state.source
        locked_key = group_state.locked_env_key
        if source in ("env", "saved"):
            effective_val = group_state.raw_values.get(spec.name)
    else:
        if setup_env.set_outside_app(spec.name):
            source = "env"
            locked_key = spec.name
            raw = at_start.get(spec.name)
            effective_val = raw.strip() if isinstance(raw, str) and raw.strip() else None
        elif spec.name in saved_rows:
            source = "saved"
            effective_val = saved_rows.get(spec.name)
        else:
            source = "unset"

    readonly = source == "env"

    value_error: str | None = None
    if spec.name == PLUGIN_MARKETPLACE_URL_KEY and effective_val:
        validated_url, url_err = validate_marketplace_url(effective_val)
        if url_err is not None or validated_url is None:
            effective_val = None
            value_error = url_err or "invalid_marketplace_url"
        else:
            effective_val = validated_url

    if spec.input_kind in ("boolean", "boolean_one") and source == "saved":
        configured = spec.name in saved_rows
    elif value_error is not None:
        configured = True
    else:
        configured = bool(effective_val)

    ts = updated_at_map.get(spec.name) if source == "saved" else None
    updated_at = ts.isoformat() if isinstance(ts, datetime) else None

    entry = {
        "name": spec.name,
        "section": spec.section,
        "label_zh": spec.label_zh,
        "label_en": spec.label_en,
        "secret": spec.secret,
        "credential_group": spec.credential_group,
        "pair_with": spec.pair_with,
        "input_kind": spec.input_kind,
        "requires_restart": spec.requires_restart,
        "test_kind": spec.test_kind,
        "owner": serialize_field_owner(spec.owner),
        "owner_enabled": owner_enabled,
        "configured": configured,
        "source": source,
        "readonly": readonly,
        "updated_at": updated_at,
    }
    if locked_key is not None:
        entry["locked_by_env_key"] = locked_key
    if value_error is not None:
        entry["value_error"] = value_error
    if not spec.secret:
        # Invalid marketplace URL hides raw value.
        entry["value"] = None if value_error is not None else effective_val
    if spec.input_kind in ("boolean", "boolean_one"):
        entry["effective_value"] = resolve_runtime_boolean_setting(
            spec.name,
            input_kind=spec.input_kind,
            profile=profile,
        )
    return entry


@router.get("")
async def get_deployment_settings_endpoint(
    user_id: AdminSessionUserId,
) -> JSONResponse:
    """Return profile-filtered deployment credential metadata, sources, and callback URLs."""
    _ = user_id
    profile = resolve_profile()
    _loaded_catalog, catalog_available = (
        await dc_catalog.try_ensure_team_catalog_loaded_for_deployment_credentials()
    )
    with dc_catalog.catalog_eval_scope():
        revision, saved_rows, updated_at_map = await read_settings_snapshot_detailed()
        at_start = setup_env._snapshot()
        current_env = _build_merged_env_for_validation(saved_rows, at_start)

        visible_specs = get_field_specs(
            profile=profile,
            env_view=current_env,
            only_enabled=True,
            include_llm=catalog_available,
        )
        fields = [
            _resolve_field_view(
                spec,
                revision=revision,
                saved_rows=saved_rows,
                updated_at_map=updated_at_map,
                profile=profile,
                owner_enabled=True,
            )
            for spec in visible_specs
        ]

        public_url = get_dalton_public_app_url()
        google_eligible, google_reason = google_redirect_uri_eligible(public_url)
        applied_revision, any_worker_unapplied = await aggregate_worker_applied_state(
            local_applied_revision=get_applied_revision(),
            local_unapplied=bool(setup_apply._unapplied),
        )
        pending_apply = bool(applied_revision < revision or any_worker_unapplied)

        content: dict[str, Any] = {
            "profile": profile.value,
            "revision": revision,
            "applied_revision": applied_revision,
            "pending_apply": pending_apply,
            "encryption_configured": encryption_configured(),
            "fields": fields,
            "redirect_uris": {
                "google": build_integration_redirect_uri("google"),
                "feishu": build_integration_redirect_uri("feishu"),
            },
            "feishu_events_url": build_feishu_integration_events_url(),
            "google_redirect_uri_eligible": google_eligible,
            "google_redirect_uri_reason": google_reason,
            # What an empty field falls back to on this install (placeholders).
            "defaults": {
                "brand_name": get_default_brand_name(),
                "timezone": get_profile_dalton_config(profile).timezone,
                "embedding_provider": (
                    DEFAULT_EVERFLOW_PROVIDER
                    if profile is DeploymentProfile.EVERFLOW
                    else "openai"
                ),
            },
        }

        content["required_cloud_providers"] = list(
            compute_required_cloud_providers(current_env)
        )
        content["existing_cloud_computer_counts"] = (
            await read_existing_cloud_computer_counts()
        )
        try:
            content["search_routing"] = resolve_deployment_search_routing(
                profile=profile,
            )
        except Exception as exc:
            logger.warning(
                "Failed to resolve deployment search routing (web providers manifest unavailable): %s",
                exc,
            )
            content["search_routing"] = {
                "configured_search_api": None,
                "primary_provider": None,
                "primary_display_name": None,
                "providers": {},
            }

        env_with_gateway_on = dict(current_env)
        env_with_gateway_on[dc_catalog.DALTON_CAP_CHANNEL_GATEWAY_KEY] = "true"
        channel_sub_states: dict[str, bool] = {}
        for spec in get_field_specs(profile=profile, include_llm=False):
            if (
                spec.section == "channels"
                and spec.input_kind in ("boolean", "boolean_one")
                and spec.name != dc_catalog.DALTON_CAP_CHANNEL_GATEWAY_KEY
            ):
                channel_sub_states[spec.name] = resolve_runtime_boolean_setting(
                    spec.name,
                    input_kind=spec.input_kind,
                    profile=profile,
                    environ=env_with_gateway_on,
                )
        if channel_sub_states:
            content["channel_subordinate_switch_states"] = channel_sub_states

        content["model_catalog_available"] = catalog_available
        content["whisper_worker_eligible"] = dc_catalog.is_whisper_worker_eligible(
            current_env,
            profile=profile,
        )

    return JSONResponse(
        status_code=200,
        content=content,
        headers=_NO_STORE_HEADERS,
    )


@router.put("")
async def put_deployment_settings_endpoint(
    request: Request,
    body: DeploymentSettingsUpdateRequest,
    user_id: AdminSessionUserId,
) -> JSONResponse:
    """Atomically save or clear allowlisted deployment credentials and return the new revision."""
    result = await write_settings(
        body.values,
        expected_revision=body.expected_revision,
        actor_user_id=user_id,
        client_ip=extract_client_ip(request),
        profile=resolve_profile(),
        key_pools=body.key_pools,
        confirm_url_rebind=body.confirm_url_rebind,
        confirm_cloud_key_rotation=body.confirm_cloud_key_rotation,
    )
    return JSONResponse(
        status_code=200,
        content={
            "revision": result.revision,
            "changed": list(result.changed_names),
            "pending_apply": result.pending_apply,
            "warnings": list(result.warnings),
        },
        headers=_NO_STORE_HEADERS,
    )


@router.post("/test")
async def test_deployment_settings_endpoint(
    body: DeploymentSettingsTestRequest,
    user_id: AdminSessionUserId,
) -> JSONResponse:
    """Run a live official-endpoint credential probe without logging or returning secrets."""
    _ = user_id
    probe_result = await run_credential_probe(
        body.target,
        body.values,
        capability_drafts=body.capability_drafts,
        profile=resolve_profile(),
        expected_revision=body.expected_revision,
        slot=body.slot,
        confirm_url_rebind=body.confirm_url_rebind,
    )
    return JSONResponse(
        status_code=200,
        content=probe_result.to_dict(),
        headers=_NO_STORE_HEADERS,
    )


@router.get("/research-sources")
async def get_research_source_access_endpoint(
    user_id: AdminSessionUserId,
) -> JSONResponse:
    """Return all loaded research data sources and their effective external-readability settings."""
    _ = user_id
    from src.dalton.research_source_access import list_research_sources_with_overrides

    revision, sources = await list_research_sources_with_overrides(
        profile=resolve_profile(),
    )
    return JSONResponse(
        status_code=200,
        content={
            "revision": revision,
            "encryption_configured": encryption_configured(),
            "sources": [src.to_dict() for src in sources],
        },
        headers=_NO_STORE_HEADERS,
    )


@router.put("/research-sources")
async def put_research_source_access_endpoint(
    request: Request,
    body: ResearchSourceAccessUpdateRequest,
    user_id: AdminSessionUserId,
) -> JSONResponse:
    """Atomically update admin per-source external-readability overrides with audit trail."""
    from src.dalton.research_source_access import (
        list_research_sources_with_overrides,
        write_research_source_overrides,
    )

    write_result = await write_research_source_overrides(
        body.overrides,
        expected_revision=body.expected_revision,
        actor_user_id=user_id,
        client_ip=extract_client_ip(request),
    )
    revision, sources = await list_research_sources_with_overrides(
        profile=resolve_profile(),
    )
    return JSONResponse(
        status_code=200,
        content={
            "revision": write_result.revision if write_result.revision >= revision else revision,
            "changed": list(write_result.changed_sources),
            "sources": [src.to_dict() for src in sources],
        },
        headers=_NO_STORE_HEADERS,
    )
