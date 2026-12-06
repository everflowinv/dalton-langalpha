"""FastAPI router for Dalton audio transcription jobs (`/api/v1/dalton/transcriptions*`).

Follows `src/server/AGENTS.md` layering: router orchestrates service calls only;
all SQL lives in `src/dalton/database/transcriptions.py`.
"""

from __future__ import annotations

import hmac
import inspect
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from src.dalton.services.transcriptions import (
    abort_transcription_upload,
    cancel_transcription_job,
    complete_transcription_upload,
    get_transcription_job_result,
    get_transcription_job_status,
    get_transcription_usage_report,
    is_transcription_enabled,
    is_transcription_ticket_token,
    prepare_transcription_job,
    resubmit_transcription_job,
    retry_transcription_job,
    sign_transcription_upload_part,
    start_transcription_upload,
    stream_transcription_job_raw_result,
    submit_transcription_job,
    verify_transcription_ticket,
)
from src.dalton.settings import get_dalton_settings, get_dalton_transcription_token
from src.server.utils.api import admit_caller, get_current_user_id, handle_api_exceptions

logger = logging.getLogger(__name__)

def _require_dalton_enabled() -> None:
    """Single gate every endpoint passes through (via `_resolve_caller_and_ticket` or directly).

    Both checks read as "feature does not exist" (404), never 403/503: the
    transcription master switch is off exactly when the deployment must not
    expose the feature at all.
    """
    if not get_dalton_settings().enabled:
        raise HTTPException(status_code=404, detail="Dalton mode disabled")
    if not is_transcription_enabled():
        raise HTTPException(status_code=404, detail="Transcription is not enabled")


_optional_bearer = HTTPBearer(auto_error=False)


def _enforce_dev_fallback_ticket_loopback(request: Request) -> None:
    """Restrict dev-fallback transcription tickets to direct loopback non-proxied requests.

    Enforced regardless of whether ``LANGALPHA_OWNER_SECRET`` is configured: if the
    ticket signing key is the predictable ``dalton-local-dev-transcription-ticket-seed:*``
    fallback, any remote or reverse-proxied request is refused with HTTP 401.
    """
    from src.dalton.auth.dispatch import is_trusted_local_loopback_request
    from src.dalton.settings import is_dalton_transcription_ticket_using_dev_fallback

    if is_dalton_transcription_ticket_using_dev_fallback():
        if not is_trusted_local_loopback_request(request.scope):
            raise HTTPException(
                status_code=401,
                detail="Development fallback transcription tickets require a direct loopback request",
            )


async def _transcription_caller_gate(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
) -> None:
    """Enforce account-suspension admission on every transcription route (ticket or session)."""
    from src.dalton.company_identity import reject_company_system_auth

    has_ticket, raw_ticket = _extract_ticket_from_request(request, credentials)
    if has_ticket:
        # `/usage` takes sessions only: refuse any ticket, valid or not, before verifying it,
        # so an expired ticket still gets the endpoint's 403 rather than the verifier's 401.
        if request.url.path.rstrip("/").endswith("/usage"):
            raise HTTPException(
                status_code=403,
                detail="Task ticket cannot query aggregate usage reports",
            )
        _enforce_dev_fallback_ticket_loopback(request)
        claims = verify_transcription_ticket(raw_ticket)
        ticket_uid = str(claims["user_id"])
        reject_company_system_auth(ticket_uid)
        await admit_caller(request, ticket_uid)
        return

    override = request.app.dependency_overrides.get(get_current_user_id)
    if callable(override):
        res = override()
        if inspect.isawaitable(res):
            res = await res
        user_id = str(res or "").strip()
        if not user_id:
            raise HTTPException(status_code=401, detail="Authentication required")
        reject_company_system_auth(user_id)
        await admit_caller(request, user_id)
        return

    user_id = await get_current_user_id(request, credentials)
    if not user_id:
        raise HTTPException(status_code=401, detail="Authentication required")
    reject_company_system_auth(user_id)


_RUNTIME_CREDENTIALS_NO_STORE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
}
_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})
_WHISPER_RUNTIME_CREDENTIAL_KEYS: tuple[str, ...] = (
    "DALTON_WHISPER_API_KEY",
    "DALTON_WHISPER_MODEL",
    "DALTON_WHISPER_RESPONSE_FORMAT",
    "DALTON_WHISPER_ALLOW_NO_AUTH",
)


def _extract_internal_transcription_token(request: Request) -> str:
    auth_header = request.headers.get("authorization", "").strip()
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return ""


def _require_internal_transcription_token(request: Request) -> None:
    configured = get_dalton_transcription_token()
    supplied = _extract_internal_transcription_token(request)
    if (
        not configured
        or not supplied
        or not hmac.compare_digest(supplied.encode("utf-8"), configured.encode("utf-8"))
    ):
        raise HTTPException(
            status_code=401,
            detail="Unauthorized",
            headers=_RUNTIME_CREDENTIALS_NO_STORE_HEADERS,
        )


def _build_transcription_runtime_credentials_payload() -> dict[str, Any]:
    """Assemble startup Whisper runtime credentials via ``get_credential_group()``."""
    from src.dalton.deployment_credentials import get_credential_group
    from src.dalton.deployment_credentials.snapshot import get_active_snapshot

    try:
        whisper_group = get_credential_group("whisper_asr")
    except Exception as exc:
        logger.warning(
            "Failed to read whisper_asr credential group (%s); returning empty startup credentials",
            type(exc).__name__,
        )
        try:
            revision = get_active_snapshot().revision
        except Exception:
            revision = 0
        return {
            "revision": revision,
            "credentials": {},
        }

    credentials: dict[str, str] = {}
    for key in _WHISPER_RUNTIME_CREDENTIAL_KEYS:
        val = str(whisper_group.values.get(key) or "").strip()
        if val:
            credentials[key] = val

    allow_no_auth = (
        credentials.get("DALTON_WHISPER_ALLOW_NO_AUTH", "").strip().lower()
        in _TRUTHY_VALUES
    )
    if allow_no_auth:
        credentials.pop("DALTON_WHISPER_API_KEY", None)

    return {
        "revision": whisper_group.revision,
        "credentials": credentials,
    }


_internal_router = APIRouter(
    prefix="/api/v1/dalton/transcriptions",
    tags=["Dalton Transcriptions"],
    dependencies=[Depends(_require_dalton_enabled)],
)


@_internal_router.post(
    "/internal/runtime-credentials",
    dependencies=[Depends(_require_internal_transcription_token)],
)
async def internal_transcription_runtime_credentials_endpoint() -> JSONResponse:
    """Return transcription-only deployment credentials for ``dalton-transcription`` startup."""
    payload = _build_transcription_runtime_credentials_payload()
    return JSONResponse(
        status_code=200,
        content=payload,
        headers=_RUNTIME_CREDENTIALS_NO_STORE_HEADERS,
    )


# A router dependency runs before FastAPI validates query and body parameters,
# so a switched-off deployment answers 404 even to a malformed request.
_user_router = APIRouter(
    prefix="/api/v1/dalton/transcriptions",
    tags=["Dalton Transcriptions"],
    dependencies=[Depends(_require_dalton_enabled), Depends(_transcription_caller_gate)],
)


class CreateOrSubmitTranscriptionRequest(BaseModel):
    """Request body for `POST /api/v1/dalton/transcriptions`.

    Caller identity fields (if any are smuggled in by a client) are ignored;
    accounting identity always comes from the verified ticket or backend auth.
    """

    model_config = ConfigDict(extra="ignore")

    job_id: str | None = None
    workspace_id: str | None = None
    thread_id: str | None = None
    source_object_key: str | None = None
    source_size_bytes: int | None = Field(default=None, gt=0)
    source_sha256: str | None = None
    language: str | None = None
    hotwords: list[str] | str | None = None
    submit: bool = True


def _extract_ticket_from_request(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
) -> tuple[bool, str]:
    """Return `(has_ticket_header, raw_ticket)` from `X-Dalton-Transcription-Ticket` or Bearer token."""
    if "x-dalton-transcription-token" in request.headers:
        return True, request.headers.get("x-dalton-transcription-token", "").strip()
    if "x-dalton-transcription-ticket" in request.headers:
        return True, request.headers.get("x-dalton-transcription-ticket", "").strip()
    if credentials is not None and credentials.credentials:
        raw = credentials.credentials.strip()
        if is_transcription_ticket_token(raw) or raw.count(".") == 1:
            return True, raw
    return False, ""


async def _resolve_caller_and_ticket(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    *,
    required_op: str,
    expected_job_id: str | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Authenticate caller via task ticket (if present) or standard backend user auth.

    Never reads `X-Dalton-User`, `X-Dalton-Workspace`, or `X-Dalton-Thread` headers.
    """
    _require_dalton_enabled()
    from src.dalton.company_identity import reject_company_system_auth

    has_ticket, raw_ticket = _extract_ticket_from_request(request, credentials)
    if has_ticket:
        _enforce_dev_fallback_ticket_loopback(request)
        claims = verify_transcription_ticket(
            raw_ticket,
            required_op=required_op,
            expected_job_id=expected_job_id,
        )
        ticket_uid = str(claims["user_id"])
        reject_company_system_auth(ticket_uid)
        await admit_caller(request, ticket_uid)
        return ticket_uid, claims

    override = request.app.dependency_overrides.get(get_current_user_id)
    if callable(override):
        res = override()
        if inspect.isawaitable(res):
            res = await res
        user_id = str(res or "").strip()
        if not user_id:
            raise HTTPException(status_code=401, detail="Authentication required")
        reject_company_system_auth(user_id)
        await admit_caller(request, user_id)
    else:
        user_id = await get_current_user_id(request, credentials)
        if not user_id:
            raise HTTPException(status_code=401, detail="Authentication required")
        reject_company_system_auth(user_id)
    return user_id, None


@_user_router.post("")
@handle_api_exceptions("create or submit transcription job", logger)
async def create_or_submit_transcription_endpoint(
    body: CreateOrSubmitTranscriptionRequest,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
) -> dict[str, Any]:
    caller_user_id, ticket_claims = await _resolve_caller_and_ticket(
        request,
        credentials,
        required_op="submit",
        expected_job_id=body.job_id if body.job_id else None,
    )

    if not body.submit:
        if ticket_claims is not None:
            raise HTTPException(
                status_code=403,
                detail="Task ticket cannot prepare a new transcription job",
            )
        if (
            not body.workspace_id
            or not body.source_object_key
            or body.source_size_bytes is None
            or not body.source_sha256
        ):
            raise HTTPException(
                status_code=400,
                detail="workspace_id, source_object_key, source_size_bytes, and source_sha256 are required",
            )
        job, _ticket, exp_ts = await prepare_transcription_job(
            user_id=caller_user_id,
            workspace_id=body.workspace_id,
            thread_id=body.thread_id,
            source_filename=Path(body.source_object_key).name,
            source_size_bytes=body.source_size_bytes,
            source_sha256=body.source_sha256,
            language=body.language,
            hotwords=body.hotwords,
            source_object_key=body.source_object_key,
        )
        return {"ok": True, "job": job, "ticket_expires_at": exp_ts}

    job = await submit_transcription_job(
        caller_user_id=caller_user_id,
        job_id=body.job_id,
        workspace_id=body.workspace_id,
        thread_id=body.thread_id,
        source_object_key=body.source_object_key,
        source_size_bytes=body.source_size_bytes,
        source_sha256=body.source_sha256,
        language=body.language,
        hotwords=body.hotwords,
        ticket_claims=ticket_claims,
    )
    return {"ok": True, "job": job}


@_user_router.get("/usage")
@handle_api_exceptions("get transcription usage report", logger)
async def get_transcription_usage_endpoint(
    request: Request,
    user_id: str | None = None,
    workspace_id: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 500,
    offset: int = 0,
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
) -> dict[str, Any]:
    _require_dalton_enabled()
    has_ticket, _raw_ticket = _extract_ticket_from_request(request, credentials)
    if has_ticket:
        raise HTTPException(
            status_code=403,
            detail="Task ticket cannot query aggregate usage reports",
        )
    override = request.app.dependency_overrides.get(get_current_user_id)
    if callable(override):
        res = override()
        if inspect.isawaitable(res):
            res = await res
        caller_user_id = str(res or "").strip()
    else:
        caller_user_id = await get_current_user_id(request, credentials)
    if not caller_user_id:
        raise HTTPException(status_code=401, detail="Authentication required")

    return await get_transcription_usage_report(
        caller_user_id=caller_user_id,
        target_user_id=user_id,
        workspace_id=workspace_id,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
        offset=offset,
    )


async def _parse_optional_json_body(request: Request) -> dict[str, Any]:
    raw_bytes = await request.body()
    if not raw_bytes or not raw_bytes.strip():
        return {}
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Request body must be valid JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")
    return payload


async def _require_upload_ticket(
    job_id: str,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
) -> tuple[str, dict[str, Any]]:
    caller_user_id, ticket_claims = await _resolve_caller_and_ticket(
        request,
        credentials,
        required_op="upload",
        expected_job_id=job_id,
    )
    if ticket_claims is None:
        raise HTTPException(
            status_code=403,
            detail="Upload endpoints require a valid transcription task ticket",
        )
    return caller_user_id, ticket_claims


@_user_router.post("/{job_id}/upload/start")
@handle_api_exceptions("start transcription multipart upload", logger)
async def start_transcription_upload_endpoint(
    job_id: str,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
) -> dict[str, Any]:
    caller_user_id, ticket_claims = await _require_upload_ticket(job_id, request, credentials)
    raw_body = await _parse_optional_json_body(request)
    return await start_transcription_upload(
        job_id=job_id,
        caller_user_id=caller_user_id,
        ticket_claims=ticket_claims,
        raw_body=raw_body,
    )


@_user_router.post("/{job_id}/upload/part")
@handle_api_exceptions("sign transcription multipart upload part", logger)
async def sign_transcription_upload_part_endpoint(
    job_id: str,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
) -> dict[str, Any]:
    caller_user_id, ticket_claims = await _require_upload_ticket(job_id, request, credentials)
    raw_body = await _parse_optional_json_body(request)
    if "part_number" not in raw_body:
        raise HTTPException(status_code=400, detail="part_number is required")
    return await sign_transcription_upload_part(
        job_id=job_id,
        caller_user_id=caller_user_id,
        ticket_claims=ticket_claims,
        part_number=raw_body.get("part_number"),
        upload_id=raw_body.get("upload_id"),
        raw_body=raw_body,
    )


@_user_router.post("/{job_id}/upload/complete")
@handle_api_exceptions("complete transcription multipart upload", logger)
async def complete_transcription_upload_endpoint(
    job_id: str,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
) -> dict[str, Any]:
    caller_user_id, ticket_claims = await _require_upload_ticket(job_id, request, credentials)
    raw_body = await _parse_optional_json_body(request)
    if bool(raw_body.get("abort")):
        return await abort_transcription_upload(
            job_id=job_id,
            caller_user_id=caller_user_id,
            ticket_claims=ticket_claims,
            upload_id=raw_body.get("upload_id"),
            reason=str(raw_body.get("reason") or "").strip() or None,
            raw_body=raw_body,
        )
    return await complete_transcription_upload(
        job_id=job_id,
        caller_user_id=caller_user_id,
        ticket_claims=ticket_claims,
        upload_id=raw_body.get("upload_id"),
        raw_body=raw_body,
    )


@_user_router.post("/{job_id}/upload/abort")
@handle_api_exceptions("abort transcription multipart upload", logger)
async def abort_transcription_upload_endpoint(
    job_id: str,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
) -> dict[str, Any]:
    caller_user_id, ticket_claims = await _require_upload_ticket(job_id, request, credentials)
    raw_body = await _parse_optional_json_body(request)
    return await abort_transcription_upload(
        job_id=job_id,
        caller_user_id=caller_user_id,
        ticket_claims=ticket_claims,
        upload_id=raw_body.get("upload_id"),
        reason=str(raw_body.get("reason") or "").strip() or None,
        raw_body=raw_body,
    )


@_user_router.get("/{job_id}")
@handle_api_exceptions("get transcription job status", logger)
async def get_transcription_status_endpoint(
    job_id: str,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
) -> dict[str, Any]:
    caller_user_id, _ticket_claims = await _resolve_caller_and_ticket(
        request,
        credentials,
        required_op="status",
        expected_job_id=job_id,
    )
    return await get_transcription_job_status(
        job_id=job_id,
        caller_user_id=caller_user_id,
    )


@_user_router.get("/{job_id}/result")
@handle_api_exceptions("get transcription job result", logger)
async def get_transcription_result_endpoint(
    job_id: str,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
) -> dict[str, Any]:
    caller_user_id, _ticket_claims = await _resolve_caller_and_ticket(
        request,
        credentials,
        required_op="result",
        expected_job_id=job_id,
    )
    return await get_transcription_job_result(
        job_id=job_id,
        caller_user_id=caller_user_id,
    )


@_user_router.get("/{job_id}/result/raw")
@handle_api_exceptions("stream transcription job raw result", logger)
async def get_transcription_raw_result_endpoint(
    job_id: str,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
) -> StreamingResponse:
    caller_user_id, _ticket_claims = await _resolve_caller_and_ticket(
        request,
        credentials,
        required_op="result",
        expected_job_id=job_id,
    )
    byte_iter = await stream_transcription_job_raw_result(
        job_id=job_id,
        caller_user_id=caller_user_id,
    )
    return StreamingResponse(byte_iter, media_type="application/json")


@_user_router.post("/{job_id}/retry")
@handle_api_exceptions("retry transcription job", logger)
async def retry_transcription_endpoint(
    job_id: str,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
) -> dict[str, Any]:
    caller_user_id, _ticket_claims = await _resolve_caller_and_ticket(
        request,
        credentials,
        required_op="retry",
        expected_job_id=job_id,
    )
    return await retry_transcription_job(
        job_id=job_id,
        caller_user_id=caller_user_id,
    )


@_user_router.post("/{job_id}/resubmit")
@handle_api_exceptions("resubmit transcription job", logger)
async def resubmit_transcription_endpoint(
    job_id: str,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
) -> dict[str, Any]:
    caller_user_id, _ticket_claims = await _resolve_caller_and_ticket(
        request,
        credentials,
        required_op="resubmit",
        expected_job_id=job_id,
    )
    return await resubmit_transcription_job(
        job_id=job_id,
        caller_user_id=caller_user_id,
    )


@_user_router.post("/{job_id}/cancel")
@handle_api_exceptions("cancel transcription job", logger)
async def cancel_transcription_endpoint(
    job_id: str,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
) -> dict[str, Any]:
    caller_user_id, _ticket_claims = await _resolve_caller_and_ticket(
        request,
        credentials,
        required_op="cancel",
        expected_job_id=job_id,
    )
    return await cancel_transcription_job(
        job_id=job_id,
        caller_user_id=caller_user_id,
    )


router = APIRouter()
router.include_router(_internal_router)
router.include_router(_user_router)

__all__ = ["router"]
