"""Service layer for chat composer large-file uploads and sandbox materialization.

Enforces byte limits (1 byte .. 200 MiB per file, 600 MiB per message, 30/60 MiB
inline budget), owner and workspace/Home access, bounded streaming part uploads,
idempotent completion/cancellation across workers, periodic MinIO cleanup under
``chat-uploads/``, and verified sandbox materialization via ``pull_direct`` (with
a bounded 4 MiB chunked fallback when direct pull is unavailable).
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import math
import os
import posixpath
import re
import shlex
import time
from typing import Any, TypeVar
import uuid

from fastapi import HTTPException

from harness.core.paths import WorkspaceLayout, lexical_path
from harness.core.project_context import ProjectContext, current_project
from harness.core.sandbox.retry import RetryPolicy
from src.dalton import chat_upload_storage as storage
from src.dalton.database import chat_uploads as db
from src.dalton.profile import is_core_profile
from src.dalton.settings import (
    get_chat_upload_part_idle_timeout_s,
    get_chat_upload_part_total_timeout_s,
    get_dalton_chat_upload_signing_secret,
    get_dalton_settings,
    get_internal_service_token,
    is_chat_upload_cleanup_enabled,
)
from src.server.database import chat_attachments as chat_attachments_db
from src.server.database.blob_keys import RELAY_MAX_BYTES
from src.server.database.home_workspace import (
    get_home_workspace_id,
    is_home_id,
    is_reserved_row,
)
from src.server.services import chat_attachments as chat_attachments_svc
from src.server.services.computer_disk import CRITICAL_FREE_BYTES, disk_command, parse_df
from src.server.services.egress.reachability import effective_relay_base_url
from src.server.services.persistence.transfer import (
    held_bytes_budget,
    pull_direct,
    transfer_timeout_s,
)
from src.server.services.store_multipart import shown_state
from src.server.services.turn_runtime import requested_workspace, turn_route
from src.server.utils.multimodal_context import data_url_decoded_size
from src.utils.storage import get_bytes as get_upstream_attachment_bytes

logger = logging.getLogger(__name__)

_MIB = 1024 * 1024

MAX_CHAT_UPLOAD_BYTES = 200 * _MIB
MAX_TOTAL_MESSAGE_UPLOAD_BYTES = 600 * _MIB
# Same as the composer (web MAX_FILES) and upstream MAX_UPLOADED_PER_TURN.
MAX_MESSAGE_ATTACHMENTS = 10

MAX_INLINE_FILE_BYTES = 30 * _MIB
MAX_INLINE_TOTAL_BYTES = 60 * _MIB

CHAT_UPLOAD_PART_SIZE = 8 * _MIB
# Leave headroom for one workspace switch before prior cancellations settle;
# total unaccepted byte quota below stays unchanged.
MAX_ACTIVE_USER_UPLOADS = 2 * MAX_MESSAGE_ATTACHMENTS
MAX_ACTIVE_USER_UPLOAD_BYTES = 1000 * _MIB

UPLOADING_TTL = timedelta(hours=6)
COMPLETE_LEASE = timedelta(minutes=5)
READY_UNUSED_TTL = timedelta(hours=24)
PROVISIONAL_CLAIM_TTL = timedelta(minutes=15)

CLEANUP_INTERVAL_S = 300.0
CLEANUP_BATCH_LIMIT = 25

_FALLBACK_CHUNK_BYTES = 4 * _MIB
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_CHAR_RE = re.compile(r"[^A-Za-z0-9._-]+")
_B64URL_RE = re.compile(r"\A[A-Za-z0-9_-]+\Z")

# Short-lived, single-object HMAC token parameters for the core-profile sandbox
# download relay (`GET /api/v1/dalton/chat-uploads/sandbox-object`, token passed in
# `X-Dalton-Relay-Token` header so it never enters URL access logs).
SANDBOX_OBJECT_TOKEN_TYP = "dalton_chat_upload_sandbox_obj"
SANDBOX_OBJECT_TOKEN_HEADER = "X-Dalton-Relay-Token"
DEFAULT_SANDBOX_OBJECT_TOKEN_TTL_S = 900
MAX_SANDBOX_OBJECT_TOKEN_TTL_S = 1800
_SANDBOX_OBJECT_HMAC_PURPOSE = b"dalton-chat-upload-sandbox-object-v1"
_MIN_SIGNING_SECRET_LEN = 16
_FORBIDDEN_PUBLIC_SIGNING_SEEDS = frozenset(
    {
        "langalpha-local-dev-encryption-key",
        "changeme",
        "secret",
        "password",
    }
)
_STREAM_EOF = object()

# Bounds concurrent in-flight 8 MiB part buffers in one backend worker process.
_PART_UPLOAD_SEMAPHORE = asyncio.Semaphore(6)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    padded = encoded + "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _is_acceptable_signing_seed(candidate: str) -> bool:
    cleaned = candidate.strip()
    if len(cleaned) < _MIN_SIGNING_SECRET_LEN:
        return False
    lowered = cleaned.lower()
    if lowered in _FORBIDDEN_PUBLIC_SIGNING_SEEDS:
        return False
    if lowered.startswith("dalton-local-dev-"):
        return False
    return True


def _get_sandbox_object_hmac_key() -> bytes | None:
    """Derive a dedicated HMAC-SHA256 signing key from a random deployment secret.

    Accepts only ``DALTON_CHAT_UPLOAD_SIGNING_SECRET`` or ``INTERNAL_SERVICE_TOKEN``.
    Rejects empty, short, or known public/predictable seeds; returns ``None`` so
    callers fail closed with HTTP 503.
    """
    for raw_seed in (
        get_dalton_chat_upload_signing_secret(),
        get_internal_service_token(),
    ):
        seed = raw_seed.strip()
        if not seed:
            continue
        if not _is_acceptable_signing_seed(seed):
            logger.warning(
                "Refusing weak or predictable sandbox relay signing secret"
            )
            return None
        return hmac.new(
            seed.encode("utf-8"),
            _SANDBOX_OBJECT_HMAC_PURPOSE,
            hashlib.sha256,
        ).digest()
    return None


def mint_sandbox_object_token(
    *,
    upload_id: str,
    workspace_id: str,
    object_key: str,
    size_bytes: int,
    sha256_hex: str,
    ttl_s: int = DEFAULT_SANDBOX_OBJECT_TOKEN_TTL_S,
    now_ts: int | None = None,
) -> tuple[str, int]:
    """Mint a short-lived, single-object HMAC-SHA256 download token for a sandbox."""
    hmac_key = _get_sandbox_object_hmac_key()
    if not hmac_key:
        raise HTTPException(
            status_code=503,
            detail="Chat upload sandbox relay signing key is not configured",
        )
    uid = str(upload_id or "").strip()
    ws = str(workspace_id or "").strip()
    key = str(object_key or "").strip()
    digest = str(sha256_hex or "").strip().lower()
    size = int(size_bytes)
    if not uid or not ws:
        raise ValueError("upload_id and workspace_id are required")
    if not storage.is_chat_upload_key(key) or not storage.is_chat_upload_key_for_workspace(key, ws):
        raise ValueError(f"Refusing non-workspace chat upload key: {key!r}")
    if size < 1:
        raise ValueError("size_bytes must be positive")
    if not _SHA256_RE.match(digest):
        raise ValueError("sha256_hex must be a 64-char lowercase hex digest")

    iat = int(now_ts if now_ts is not None else time.time())
    clamped_ttl = max(1, min(int(ttl_s), MAX_SANDBOX_OBJECT_TOKEN_TTL_S))
    exp = iat + clamped_ttl
    payload = {
        "v": 1,
        "typ": SANDBOX_OBJECT_TOKEN_TYP,
        "uid": uid,
        "ws": ws,
        "key": key,
        "size": size,
        "sha256": digest,
        "iat": iat,
        "exp": exp,
    }
    payload_bytes = json.dumps(
        payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False
    ).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    sig = hmac.new(hmac_key, payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}", exp


def verify_sandbox_object_token(
    token: str,
    *,
    expected_upload_id: str | None = None,
    expected_object_key: str | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Verify HMAC signature, expiry, and single-object claims of a sandbox download token."""
    hmac_key = _get_sandbox_object_hmac_key()
    if not hmac_key:
        raise HTTPException(
            status_code=503,
            detail="Chat upload sandbox relay signing key is not configured",
        )
    cleaned = str(token or "").strip()
    parts = cleaned.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise HTTPException(status_code=401, detail="Invalid sandbox download token")

    payload_b64, sig_b64 = parts[0], parts[1]
    if not _B64URL_RE.fullmatch(payload_b64) or not _B64URL_RE.fullmatch(sig_b64):
        raise HTTPException(status_code=401, detail="Invalid sandbox download token")
    try:
        expected_sig = hmac.new(
            hmac_key, payload_b64.encode("ascii"), hashlib.sha256
        ).digest()
        supplied_sig = _b64url_decode(sig_b64)
    except Exception as exc:
        raise HTTPException(
            status_code=401, detail="Invalid sandbox download token signature"
        ) from exc
    if not hmac.compare_digest(supplied_sig, expected_sig):
        raise HTTPException(
            status_code=401, detail="Invalid sandbox download token signature"
        )

    try:
        claims = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception as exc:
        raise HTTPException(
            status_code=401, detail="Malformed sandbox download token payload"
        ) from exc

    if (
        not isinstance(claims, dict)
        or claims.get("v") != 1
        or claims.get("typ") != SANDBOX_OBJECT_TOKEN_TYP
    ):
        raise HTTPException(
            status_code=401, detail="Unsupported sandbox download token"
        )

    iat = claims.get("iat")
    exp = claims.get("exp")
    if (
        not isinstance(iat, int)
        or isinstance(iat, bool)
        or not isinstance(exp, int)
        or isinstance(exp, bool)
        or exp <= iat
        or (exp - iat) > MAX_SANDBOX_OBJECT_TOKEN_TTL_S + 60
    ):
        raise HTTPException(status_code=401, detail="Invalid sandbox download token window")

    now = int(now_ts if now_ts is not None else time.time())
    if now >= exp:
        raise HTTPException(status_code=401, detail="Sandbox download token expired")

    uid = str(claims.get("uid") or "").strip()
    ws = str(claims.get("ws") or "").strip()
    key = str(claims.get("key") or "").strip()
    sha256_hex = str(claims.get("sha256") or "").strip().lower()
    size = claims.get("size")
    if (
        not uid
        or not ws
        or not isinstance(size, int)
        or isinstance(size, bool)
        or size < 1
        or not _SHA256_RE.match(sha256_hex)
    ):
        raise HTTPException(status_code=401, detail="Malformed sandbox download token claims")
    if not storage.is_chat_upload_key(key) or not storage.is_chat_upload_key_for_workspace(key, ws):
        raise HTTPException(status_code=403, detail="Sandbox download token object scope denied")

    if expected_upload_id is not None and uid != str(expected_upload_id).strip():
        raise HTTPException(status_code=403, detail="Sandbox download token upload mismatch")
    if expected_object_key is not None and key != str(expected_object_key).strip():
        raise HTTPException(status_code=403, detail="Sandbox download token object mismatch")

    return {
        "uid": uid,
        "ws": ws,
        "key": key,
        "size": size,
        "sha256": sha256_hex,
        "iat": iat,
        "exp": exp,
    }


def _sandbox_provider_name(sandbox: Any) -> str:
    config = getattr(sandbox, "config", None)
    section = getattr(config, "sandbox", None)
    provider = getattr(section, "provider", None)
    return provider if isinstance(provider, str) and provider else "docker"


def build_sandbox_object_relay_request(
    *,
    sandbox: Any,
    upload_id: str,
    workspace_id: str,
    object_key: str,
    size_bytes: int,
    sha256_hex: str,
    expires_in: int = DEFAULT_SANDBOX_OBJECT_TOKEN_TTL_S,
    now_ts: int | None = None,
) -> tuple[str, dict[str, str]] | None:
    """Build ``(url, headers)`` for a core-profile sandbox to pull via ``sandbox-net``.

    The HMAC download token is carried strictly in ``X-Dalton-Relay-Token`` rather
    than in the URL path or query string so access logs never capture it.
    """
    provider = _sandbox_provider_name(sandbox)
    base_url = (
        (os.getenv("SERVER_SANDBOX_URL") or "").strip().rstrip("/")
        or effective_relay_base_url(provider).rstrip("/")
    )
    if not base_url:
        return None
    try:
        token, _ = mint_sandbox_object_token(
            upload_id=upload_id,
            workspace_id=workspace_id,
            object_key=object_key,
            size_bytes=size_bytes,
            sha256_hex=sha256_hex,
            ttl_s=expires_in,
            now_ts=now_ts,
        )
    except Exception as exc:
        logger.error("Failed to mint sandbox relay token for %s: %s", object_key, exc)
        return None
    return (
        f"{base_url}/api/v1/dalton/chat-uploads/sandbox-object",
        {SANDBOX_OBJECT_TOKEN_HEADER: token},
    )


async def prepare_sandbox_object_download(
    token: str,
    *,
    now_ts: int | None = None,
) -> tuple[dict[str, Any], AsyncIterator[bytes]]:
    """Validate a single-object sandbox token against the DB row and open a verified byte stream.

    Integrity verification (exact byte count and SHA-256) completes *before* the
    final chunk is yielded:
    - For single-chunk objects (<= 4 MiB), verification runs before HTTP 200
      headers are sent (mismatch raises HTTP 502).
    - For multi-chunk objects, one chunk is held back until EOF so a mismatch
      aborts the response before ``Content-Length`` bytes are delivered, never
      completing a 200 response with corrupted data.
    """
    _ensure_feature_ready()
    if not is_core_profile():
        raise HTTPException(status_code=404, detail="Not found")
    claims = verify_sandbox_object_token(token, now_ts=now_ts)
    uid = claims["uid"]
    ws = claims["ws"]
    object_key = claims["key"]
    expected_size = int(claims["size"])
    expected_sha256 = claims["sha256"]

    row = await db.get_upload(uid)
    if row is None:
        raise HTTPException(status_code=404, detail="Chat upload not found")
    if row.get("cleaned_at") is not None or row.get("state") != "ready":
        raise HTTPException(status_code=410, detail="Attachment has expired or was removed")

    # Enforce strict single-object / cross-object binding against the persisted ledger row.
    if (
        str(row.get("workspace_id") or "") != ws
        or str(row.get("object_key") or "") != object_key
        or int(row.get("size_bytes") or 0) != expected_size
        or not hmac.compare_digest(
            str(row.get("actual_sha256") or "").strip().lower(),
            expected_sha256,
        )
    ):
        raise HTTPException(
            status_code=403,
            detail="Sandbox download token does not match target upload object",
        )

    if not await db.is_upload_retained_for_recovery(uid, ws):
        raise HTTPException(status_code=410, detail="Attachment has expired or was removed")

    from src.dalton.services.member_removal_state import (
        require_member_access_not_revoked,
    )

    ws_owner_id = str(row.get("workspace_owner_user_id") or "").strip()
    upload_owner_id = str(row.get("user_id") or "").strip()
    effective_owner_id = ws_owner_id or upload_owner_id
    await require_member_access_not_revoked(effective_owner_id)

    # Read the first two chunks up front:
    # - Missing backing object fails before HTTP 200 headers.
    # - Single-chunk object is verified completely before HTTP 200 headers.
    it = storage.iter_stored_object_chunks(object_key)
    try:
        first_chunk = await asyncio.to_thread(next, it, _STREAM_EOF)
    except Exception as exc:
        try:
            await asyncio.to_thread(it.close)
        except Exception:
            pass
        logger.error("Failed to open stored object %s for sandbox relay: %s", object_key, exc)
        raise HTTPException(status_code=404, detail="Stored chat upload object unavailable") from exc

    if first_chunk is _STREAM_EOF:
        try:
            await asyncio.to_thread(it.close)
        except Exception:
            pass
        raise HTTPException(status_code=404, detail="Stored chat upload object is empty")

    assert isinstance(first_chunk, (bytes, bytearray))
    first_bytes = bytes(first_chunk)
    digest = hashlib.sha256()
    digest.update(first_bytes)
    total = len(first_bytes)

    if total > expected_size:
        try:
            await asyncio.to_thread(it.close)
        except Exception:
            pass
        raise HTTPException(
            status_code=502,
            detail="Stored chat upload object integrity check failed",
        )

    try:
        second_chunk = await asyncio.to_thread(next, it, _STREAM_EOF)
    except Exception as exc:
        try:
            await asyncio.to_thread(it.close)
        except Exception:
            pass
        logger.error("Failed reading stored object %s for sandbox relay: %s", object_key, exc)
        raise HTTPException(status_code=502, detail="Stored chat upload object read failed") from exc

    if second_chunk is _STREAM_EOF:
        try:
            await asyncio.to_thread(it.close)
        except Exception:
            pass
        actual_sha = digest.hexdigest()
        if total != expected_size or not hmac.compare_digest(actual_sha, expected_sha256):
            logger.error(
                "Sandbox relay integrity mismatch before 200 for upload_id=%s: size=%d/%d",
                uid,
                total,
                expected_size,
            )
            raise HTTPException(
                status_code=502,
                detail="Stored chat upload object integrity check failed",
            )

        async def _single_chunk_stream() -> AsyncIterator[bytes]:
            yield first_bytes
            logger.info(
                "SANDBOX_CHAT_UPLOAD_RELAY_SERVED upload_id=%s size=%d",
                uid,
                expected_size,
            )

        return (
            {
                "upload_id": uid,
                "workspace_id": ws,
                "object_key": object_key,
                "size_bytes": expected_size,
                "sha256": expected_sha256,
            },
            _single_chunk_stream(),
        )

    async def _verified_multi_chunk_stream() -> AsyncIterator[bytes]:
        nonlocal total
        try:
            # Yield first_bytes immediately; hold back the latest chunk by one step so
            # we verify total size & SHA-256 *before* yielding the final bytes.
            yield first_bytes
            assert isinstance(second_chunk, (bytes, bytearray))
            pending = bytes(second_chunk)
            total += len(pending)
            if total > expected_size:
                raise RuntimeError(
                    f"Sandbox relay object {object_key} exceeded expected size "
                    f"({total} > {expected_size})"
                )
            digest.update(pending)

            while True:
                nxt = await asyncio.to_thread(next, it, _STREAM_EOF)
                if nxt is _STREAM_EOF:
                    actual_sha = digest.hexdigest()
                    if total != expected_size or not hmac.compare_digest(
                        actual_sha, expected_sha256
                    ):
                        raise RuntimeError(
                            f"Sandbox relay integrity mismatch for {object_key}: "
                            f"size={total}/{expected_size}, sha256={actual_sha}/{expected_sha256}"
                        )
                    yield pending
                    logger.info(
                        "SANDBOX_CHAT_UPLOAD_RELAY_SERVED upload_id=%s size=%d",
                        uid,
                        expected_size,
                    )
                    break
                yield pending
                assert isinstance(nxt, (bytes, bytearray))
                pending = bytes(nxt)
                total += len(pending)
                if total > expected_size:
                    raise RuntimeError(
                        f"Sandbox relay object {object_key} exceeded expected size "
                        f"({total} > {expected_size})"
                    )
                digest.update(pending)
        finally:
            try:
                await asyncio.to_thread(it.close)
            except Exception:
                pass

    return (
        {
            "upload_id": uid,
            "workspace_id": ws,
            "object_key": object_key,
            "size_bytes": expected_size,
            "sha256": expected_sha256,
        },
        _verified_multi_chunk_stream(),
    )


def _ensure_feature_ready() -> None:
    if not get_dalton_settings().enabled:
        raise HTTPException(status_code=404, detail="Dalton mode disabled")
    if not storage.is_chat_upload_storage_configured():
        raise HTTPException(
            status_code=503,
            detail="File upload storage is not configured",
        )


def _validate_uuid(value: str, *, field_name: str = "upload_id") -> str:
    cleaned = str(value or "").strip().lower()
    try:
        return str(uuid.UUID(cleaned))
    except (ValueError, TypeError, AttributeError) as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {field_name}",
        ) from exc


def _normalize_sha256(value: str | None, *, field_name: str = "sha256") -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip().lower()
    if not cleaned:
        return None
    if not _SHA256_RE.match(cleaned):
        raise HTTPException(status_code=400, detail=f"Invalid {field_name}")
    return cleaned


def sanitize_chat_upload_filename(raw_name: str | None) -> tuple[str, str]:
    """Return ``(display_filename, safe_storage_filename)`` rejecting unsafe components."""
    raw = str(raw_name or "").replace("\x00", "").strip()
    base = posixpath.basename(raw.replace("\\", "/")).strip()
    if not base or base in (".", ".."):
        base = "attachment"
    # Strip control characters from display name while preserving Unicode titles.
    display = "".join(ch for ch in base if ch >= " " and ch != "\x7f").strip()[:200]
    if not display or display in (".", ".."):
        display = "attachment"

    stem, dot, ext = display.rpartition(".")
    if not dot or not stem:
        raw_stem, clean_ext = display, ""
    else:
        raw_stem = stem
        ext_alnum = re.sub(r"[^A-Za-z0-9]", "", ext)[:12].lower()
        clean_ext = f".{ext_alnum}" if ext_alnum else ""

    safe_stem = _SAFE_CHAR_RE.sub("_", raw_stem).strip("._-")
    if not safe_stem or safe_stem.lower().startswith("wsfiles-"):
        safe_stem = "attachment"
    safe_stem = safe_stem[:72]
    safe_name = f"{safe_stem}{clean_ext}"
    return display, safe_name


def build_sandbox_upload_rel_path(row: dict[str, Any]) -> str:
    """Deterministic workspace-relative destination ``work/uploads/<stem>_<id8><ext>``."""
    _, safe_name = sanitize_chat_upload_filename(
        row.get("safe_filename") or row.get("filename")
    )
    upload_id8 = str(row["upload_id"]).replace("-", "")[:8]
    stem, dot, ext = safe_name.rpartition(".")
    if dot and stem:
        dest_name = f"{stem[:64]}_{upload_id8}.{ext}"
    else:
        dest_name = f"{safe_name[:64]}_{upload_id8}"
    rel = lexical_path(f"work/uploads/{dest_name}")
    if not rel.startswith("work/uploads/") or rel == "work/uploads":
        raise ValueError(f"Unsafe upload target path: {rel!r}")
    return rel


def expected_part_size(row: dict[str, Any], part_number: int) -> int:
    part_count = int(row["part_count"])
    part_size = int(row["part_size"])
    size_bytes = int(row["size_bytes"])
    if part_number < 1 or part_number > part_count:
        raise HTTPException(
            status_code=400,
            detail=f"part_number must be between 1 and {part_count}",
        )
    if part_number < part_count:
        return part_size
    return size_bytes - part_size * (part_count - 1)


def _format_human_bytes(size_bytes: int) -> str:
    if size_bytes >= _MIB:
        return f"{size_bytes / _MIB:.1f} MB"
    if size_bytes >= 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes} B"


def _serialize_upload_row(row: dict[str, Any]) -> dict[str, Any]:
    uploaded_parts = row.get("uploaded_parts") or {}
    part_numbers = sorted(
        int(k) for k in uploaded_parts.keys() if str(k).isdigit()
    )
    expires_at = row.get("expires_at")
    return {
        "upload_id": str(row["upload_id"]),
        "workspace_id": str(row["workspace_id"]),
        "filename": str(row["filename"]),
        "mime_type": str(row["mime_type"]),
        "size_bytes": int(row["size_bytes"]),
        "part_size": int(row["part_size"]),
        "part_count": int(row["part_count"]),
        "uploaded_part_numbers": part_numbers,
        "state": str(row["state"]),
        "sha256": row.get("actual_sha256"),
        "expires_at": (
            expires_at.isoformat()
            if hasattr(expires_at, "isoformat")
            else expires_at
        ),
    }


async def resolve_and_verify_upload_workspace(
    user_id: str,
    workspace_id: str | None,
    *,
    is_existing_colleague_thread: bool = False,
) -> str:
    """Resolve ``workspace_id`` (including ``'home'``) and verify caller write access."""
    uid = str(user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")

    raw_ws = str(workspace_id or "").strip()
    if not raw_ws or raw_ws.lower() == "home":
        target_ws = get_home_workspace_id(uid)
    else:
        target_ws = _validate_uuid(raw_ws, field_name="workspace_id")

    ws_row = await requested_workspace(
        uid,
        target_ws,
        channel="web",
        is_existing_colleague_thread=is_existing_colleague_thread,
    )
    route = turn_route(uid, ws_row)
    return route.workspace_id


async def resolve_and_verify_file_delete_workspace(
    user_id: str,
    workspace_id: str | None,
) -> str:
    """Resolve ``workspace_id`` (including ``'home'``) and verify caller file-delete write access.

    Uses the file-access permission path (``channel="web"``, ``need="write"`` via
    ``require_workspace_access``, matching ``owned_workspace_on_computer(..., need="write")``)
    so shared writers (``web_access='rw'``) can delete files even when colleague
    conversation dispatch is disabled, while read-only or no-access users are denied.
    """
    from src.dalton.settings import is_dalton_supabase_auth_enabled
    from src.dalton.sharing import require_team_reader, require_workspace_access
    from src.server.utils.api import require_workspace_owner

    uid = str(user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")

    raw_ws = str(workspace_id or "").strip()
    if not raw_ws or raw_ws.lower() == "home":
        target_ws = get_home_workspace_id(uid)
    else:
        target_ws = _validate_uuid(raw_ws, field_name="workspace_id")

    ws_row = await db.get_workspace_permission_row(target_ws)
    if ws_row is not None and ws_row.get("status") == "deleted":
        ws_row = None

    if ws_row is None and is_home_id(uid, target_ws):
        if is_dalton_supabase_auth_enabled():
            await require_team_reader(uid)
        return get_home_workspace_id(uid)

    if ws_row is None:
        raise HTTPException(status_code=404, detail="Workspace not found")

    if is_dalton_supabase_auth_enabled():
        verified_ws = await require_workspace_access(
            target_ws,
            uid,
            channel="web",
            need="write",
            workspace=ws_row,
        )
    else:
        require_workspace_owner(ws_row, user_id=uid)
        verified_ws = ws_row

    route = turn_route(uid, verified_ws)
    return route.workspace_id


async def initiate_chat_upload(
    *,
    user_id: str,
    workspace_id: str | None,
    filename: str,
    size_bytes: int,
    mime_type: str | None = None,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    """Validate limits and workspace permissions, open S3 multipart upload, and persist row."""
    _ensure_feature_ready()

    if int(size_bytes) <= 0:
        raise HTTPException(status_code=400, detail="File is empty")
    if int(size_bytes) > MAX_CHAT_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail="File exceeds the 200 MB limit",
        )

    normalized_sha = _normalize_sha256(expected_sha256, field_name="sha256")
    resolved_ws = await resolve_and_verify_upload_workspace(user_id, workspace_id)
    display_name, safe_name = sanitize_chat_upload_filename(filename)
    clean_mime = (
        str(mime_type or "").strip().split(";")[0].strip()[:120]
        or "application/octet-stream"
    )

    upload_id = str(uuid.uuid4())
    part_size = CHAT_UPLOAD_PART_SIZE
    part_count = max(1, math.ceil(int(size_bytes) / part_size))
    object_key = storage.build_chat_upload_key(resolved_ws, upload_id, safe_name)

    store_upload_id = await asyncio.to_thread(
        storage.open_multipart_upload,
        object_key,
        content_type=clean_mime,
    )
    if not store_upload_id:
        raise HTTPException(
            status_code=503,
            detail="Could not start file upload. Please try again.",
        )

    try:
        row = await db.create_upload_guarded(
            upload_id=upload_id,
            user_id=user_id,
            workspace_id=resolved_ws,
            filename=display_name,
            safe_filename=safe_name,
            mime_type=clean_mime,
            size_bytes=int(size_bytes),
            part_size=part_size,
            part_count=part_count,
            object_key=object_key,
            store_upload_id=store_upload_id,
            expected_sha256=normalized_sha,
            ttl=UPLOADING_TTL,
            max_active_uploads=MAX_ACTIVE_USER_UPLOADS,
            max_active_bytes=MAX_ACTIVE_USER_UPLOAD_BYTES,
        )
    except Exception:
        await asyncio.to_thread(
            storage.abort_multipart_upload, object_key, store_upload_id
        )
        raise

    if row is None:
        await asyncio.to_thread(
            storage.abort_multipart_upload, object_key, store_upload_id
        )
        raise HTTPException(
            status_code=429,
            detail="Too many uploads in progress. Wait for current uploads to finish or remove one.",
        )

    return _serialize_upload_row(row)


async def _require_owned_upload(upload_id: str, user_id: str) -> dict[str, Any]:
    normalized_id = _validate_uuid(upload_id, field_name="upload_id")
    row = await db.get_upload(normalized_id)
    if not row:
        raise HTTPException(status_code=404, detail="Upload not found")
    if str(row["user_id"]) != str(user_id):
        raise HTTPException(status_code=403, detail="Forbidden")
    return row


async def _verify_upload_row_write_scope(row: dict[str, Any], user_id: str) -> str:
    """Verify owner identity, live workspace/Home write permission, and object-key scope."""
    if str(row["user_id"]) != str(user_id):
        raise HTTPException(status_code=403, detail="Forbidden")
    target_ws = str(row["workspace_id"])
    resolved_ws = await resolve_and_verify_upload_workspace(user_id, target_ws)
    if str(resolved_ws) != target_ws:
        raise HTTPException(
            status_code=403,
            detail="Attachment belongs to a different workspace",
        )
    if not storage.is_chat_upload_key_for_workspace(
        str(row.get("object_key") or ""), resolved_ws
    ):
        raise HTTPException(
            status_code=403,
            detail="Attachment storage key does not match workspace",
        )
    return resolved_ws


def _as_utc(ts: Any) -> datetime | None:
    if not isinstance(ts, datetime):
        return None
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)


def _has_live_provisional_claim(row: dict[str, Any], now_utc: datetime) -> bool:
    claims = row.get("pending_claims")
    if not isinstance(claims, dict) or not claims:
        return False
    for raw_until in claims.values():
        if not raw_until:
            continue
        try:
            parsed = datetime.fromisoformat(str(raw_until).replace("Z", "+00:00"))
        except ValueError:
            continue
        until_utc = _as_utc(parsed)
        if until_utc is not None and until_utc > now_utc:
            return True
    return False


async def get_chat_upload_status(*, upload_id: str, user_id: str) -> dict[str, Any]:
    _ensure_feature_ready()
    row = await _require_owned_upload(upload_id, user_id)
    return _serialize_upload_row(row)


def _check_part_accepting_row(
    row: dict[str, Any],
    part_number: int,
    *,
    now_utc: datetime,
    expected_sha256: str | None = None,
) -> dict[str, Any] | None:
    """Return an idempotent response dict if already ``ready``, or raise if not accepting parts."""
    state = str(row["state"])
    if state == "ready" and row.get("cleaned_at") is None:
        uploaded = (row.get("uploaded_parts") or {}).get(str(int(part_number)))
        if uploaded:
            recorded_sha = str(uploaded["sha256"])
            if expected_sha256 and not hmac.compare_digest(recorded_sha, expected_sha256):
                raise HTTPException(status_code=400, detail="Part checksum mismatch")
            return {
                "upload_id": str(row["upload_id"]),
                "part_number": int(part_number),
                "size_bytes": int(uploaded["size"]),
                "sha256": recorded_sha,
                "state": "ready",
            }
        raise HTTPException(status_code=409, detail="Upload is already completed")
    if state != "uploading" or row.get("cleaned_at") is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot upload part while upload is {state}",
        )
    exp = _as_utc(row.get("expires_at"))
    if exp is None or exp <= now_utc:
        raise HTTPException(
            status_code=410,
            detail="Upload has expired",
        )
    return None


async def receive_chat_upload_part(
    *,
    upload_id: str,
    part_number: int,
    user_id: str,
    stream: AsyncIterator[bytes],
    content_length_header: str | None = None,
    expected_part_sha256: str | None = None,
) -> dict[str, Any]:
    """Stream one bounded part from client to MinIO under idle and total deadlines."""
    _ensure_feature_ready()
    normalized_part_sha = _normalize_sha256(
        expected_part_sha256, field_name="X-Part-Sha256"
    )
    row = await _require_owned_upload(upload_id, user_id)
    await _verify_upload_row_write_scope(row, user_id)

    early_ready = _check_part_accepting_row(
        row,
        int(part_number),
        now_utc=datetime.now(timezone.utc),
        expected_sha256=normalized_part_sha,
    )
    if early_ready is not None:
        return early_ready

    expected_len = expected_part_size(row, int(part_number))

    if content_length_header is not None and str(content_length_header).strip():
        try:
            declared = int(str(content_length_header).strip())
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail="Invalid Content-Length header"
            ) from exc
        if declared > expected_len:
            raise HTTPException(
                status_code=413, detail="Part exceeds expected byte length"
            )
        if declared < expected_len:
            raise HTTPException(
                status_code=400, detail="Part is shorter than expected byte length"
            )

    idle_timeout_s = get_chat_upload_part_idle_timeout_s()
    total_timeout_s = get_chat_upload_part_total_timeout_s()
    loop = asyncio.get_running_loop()
    overall_deadline = loop.time() + total_timeout_s

    try:
        await asyncio.wait_for(
            _PART_UPLOAD_SEMAPHORE.acquire(),
            timeout=max(0.01, overall_deadline - loop.time()),
        )
    except TimeoutError as exc:
        raise HTTPException(
            status_code=408,
            detail="Part upload timed out waiting for an available upload slot",
        ) from exc

    buf = bytearray()
    payload: bytes | None = None
    etag: str | None = None
    part_sha = ""
    try:
        # Re-verify live workspace write scope, durable state, and expiry after acquiring the slot.
        row = await _require_owned_upload(upload_id, user_id)
        await _verify_upload_row_write_scope(row, user_id)
        slot_ready = _check_part_accepting_row(
            row,
            int(part_number),
            now_utc=datetime.now(timezone.utc),
            expected_sha256=normalized_part_sha,
        )
        if slot_ready is not None:
            return slot_ready

        digest = hashlib.sha256()
        aiter = stream.__aiter__()
        while True:
            remaining_total = overall_deadline - loop.time()
            if remaining_total <= 0:
                raise HTTPException(
                    status_code=408,
                    detail="Part upload exceeded total body read deadline",
                )
            step_timeout = min(idle_timeout_s, remaining_total)
            try:
                chunk = await asyncio.wait_for(aiter.__anext__(), timeout=step_timeout)
            except StopAsyncIteration:
                break
            except TimeoutError as exc:
                detail = (
                    "Part upload timed out waiting for request body bytes"
                    if remaining_total > idle_timeout_s
                    else "Part upload exceeded total body read deadline"
                )
                raise HTTPException(status_code=408, detail=detail) from exc
            if not chunk:
                continue
            if len(buf) + len(chunk) > expected_len:
                raise HTTPException(
                    status_code=413,
                    detail="Part exceeds expected byte length",
                )
            buf.extend(chunk)
            digest.update(chunk)

        if len(buf) != expected_len:
            raise HTTPException(
                status_code=400,
                detail=f"Expected {expected_len} bytes for part {part_number}, got {len(buf)}",
            )

        part_sha = digest.hexdigest()
        if normalized_part_sha and not hmac.compare_digest(part_sha, normalized_part_sha):
            raise HTTPException(
                status_code=400,
                detail="Part checksum mismatch",
            )

        # Re-check live workspace write permission, upload state, and expiry right before
        # mutating object storage so a mid-stream revocation/cancel/expiry never writes to MinIO.
        fresh = await _require_owned_upload(str(row["upload_id"]), user_id)
        await _verify_upload_row_write_scope(fresh, user_id)
        post_read_ready = _check_part_accepting_row(
            fresh,
            int(part_number),
            now_utc=datetime.now(timezone.utc),
            expected_sha256=part_sha,
        )
        if post_read_ready is not None:
            return post_read_ready

        existing_part = (fresh.get("uploaded_parts") or {}).get(str(int(part_number)))
        if (
            isinstance(existing_part, dict)
            and existing_part.get("etag")
            and int(existing_part.get("size") or 0) == expected_len
            and hmac.compare_digest(str(existing_part.get("sha256") or ""), part_sha)
        ):
            return {
                "upload_id": str(fresh["upload_id"]),
                "part_number": int(part_number),
                "size_bytes": expected_len,
                "sha256": part_sha,
                "state": str(fresh["state"]),
            }

        payload = bytes(buf)
        buf.clear()

        etag = await asyncio.to_thread(
            storage.upload_part_bytes,
            str(fresh["object_key"]),
            str(fresh["store_upload_id"]),
            part_number=int(part_number),
            data=payload,
        )
    finally:
        buf.clear()
        payload = None
        _PART_UPLOAD_SEMAPHORE.release()

    if not etag:
        raise HTTPException(
            status_code=503,
            detail="Failed to store upload part. Please retry.",
        )

    updated = await db.record_uploaded_part(
        str(row["upload_id"]),
        part_number=int(part_number),
        etag=etag,
        size_bytes=expected_len,
        sha256=part_sha,
    )
    if updated is None:
        current = await db.get_upload(str(row["upload_id"]))
        if current and current.get("state") in ("aborted", "failed"):
            if current.get("cleaned_at") is not None:
                current = (
                    await db.reopen_terminal_cleanup(str(row["upload_id"])) or current
                )
            await _cleanup_storage_objects(current, mark_cleaned_on_success=True)
        raise HTTPException(
            status_code=409,
            detail="Upload is no longer accepting parts",
        )

    return {
        "upload_id": str(updated["upload_id"]),
        "part_number": int(part_number),
        "size_bytes": expected_len,
        "sha256": part_sha,
        "state": str(updated["state"]),
    }


async def _handle_lost_completion_claim(
    upload_id: str,
    *,
    normalized_sha: str | None,
    assembled_in_this_attempt: bool = False,
    had_prior_claim: bool = False,
) -> dict[str, Any]:
    """Resolve a completion attempt whose claim was not acquired or was superseded."""
    latest = await db.get_upload(upload_id)
    if not latest:
        raise HTTPException(status_code=404, detail="Upload not found")

    latest_state = str(latest["state"])
    if latest_state == "ready" and latest.get("cleaned_at") is None:
        if normalized_sha and not hmac.compare_digest(
            str(latest.get("actual_sha256") or ""), normalized_sha
        ):
            raise HTTPException(status_code=400, detail="File checksum mismatch")
        return _serialize_upload_row(latest)

    if latest_state == "completing":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "completing_in_progress",
                "message": "Upload completion is already in progress",
            },
        )

    if latest_state in ("aborted", "failed"):
        if assembled_in_this_attempt or latest.get("cleaned_at") is None:
            target = latest
            if assembled_in_this_attempt and latest.get("cleaned_at") is not None:
                target = await db.reopen_terminal_cleanup(upload_id) or latest
            await _cleanup_storage_objects(target, mark_cleaned_on_success=True)
        detail = (
            "Upload was cancelled before completion finished"
            if latest_state == "aborted"
            else f"Upload cannot be completed (state={latest_state})"
        )
        raise HTTPException(status_code=409, detail=detail)

    if had_prior_claim and latest_state == "uploading":
        raise HTTPException(
            status_code=503,
            detail="Upload finalization was superseded. Please retry.",
        )

    raise HTTPException(status_code=409, detail="Upload is no longer active")


async def complete_chat_upload(
    *,
    upload_id: str,
    user_id: str,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    """Assemble multipart upload, stream-verify actual bytes + SHA-256, and mark ``ready``."""
    _ensure_feature_ready()
    normalized_sha = _normalize_sha256(expected_sha256, field_name="sha256")
    row = await _require_owned_upload(upload_id, user_id)
    await _verify_upload_row_write_scope(row, user_id)
    uid = str(row["upload_id"])

    if row["state"] == "ready" and row.get("cleaned_at") is None:
        if normalized_sha and not hmac.compare_digest(
            str(row.get("actual_sha256") or ""), normalized_sha
        ):
            raise HTTPException(status_code=400, detail="File checksum mismatch")
        return _serialize_upload_row(row)

    if row["state"] in ("aborted", "failed"):
        raise HTTPException(
            status_code=409,
            detail=f"Upload cannot be completed (state={row['state']})",
        )

    if (
        normalized_sha
        and row.get("expected_sha256")
        and not hmac.compare_digest(str(row["expected_sha256"]), normalized_sha)
    ):
        raise HTTPException(status_code=400, detail="File checksum mismatch")

    claimed = await db.claim_complete(
        uid,
        lease=COMPLETE_LEASE,
        expected_sha256=normalized_sha,
    )
    if claimed is None:
        return await _handle_lost_completion_claim(
            uid,
            normalized_sha=normalized_sha,
            had_prior_claim=False,
        )

    claim_token = str(claimed.get("claim_token") or "")
    if (
        normalized_sha
        and claimed.get("expected_sha256")
        and not hmac.compare_digest(str(claimed["expected_sha256"]), normalized_sha)
    ):
        await db.reopen_uploading(uid, claim_token=claim_token)
        raise HTTPException(status_code=400, detail="File checksum mismatch")

    object_key = str(claimed["object_key"])
    store_upload_id = str(claimed["store_upload_id"])
    expected_total = int(claimed["size_bytes"])
    part_count = int(claimed["part_count"])
    assembled_here = False

    try:
        parts = await asyncio.to_thread(
            storage.list_uploaded_parts, object_key, store_upload_id
        )
        if parts is None:
            # A prior attempt may have assembled the object right before losing its lease.
            held_size = await asyncio.to_thread(storage.object_size, object_key)
            if held_size is None:
                reopened = await db.reopen_uploading(uid, claim_token=claim_token)
                if reopened is None:
                    return await _handle_lost_completion_claim(
                        uid,
                        normalized_sha=normalized_sha,
                        assembled_in_this_attempt=assembled_here,
                        had_prior_claim=True,
                    )
                raise HTTPException(
                    status_code=503,
                    detail="Could not verify uploaded parts. Please retry.",
                )
        else:
            by_num = {int(p["part_number"]): p for p in parts}
            missing = [
                n
                for n in range(1, part_count + 1)
                if n not in by_num
                or int(by_num[n]["size"]) != expected_part_size(claimed, n)
            ]
            if missing:
                reopened = await db.reopen_uploading(uid, claim_token=claim_token)
                if reopened is None:
                    return await _handle_lost_completion_claim(
                        uid,
                        normalized_sha=normalized_sha,
                        assembled_in_this_attempt=assembled_here,
                        had_prior_claim=True,
                    )
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "missing_parts",
                        "missing_parts": missing,
                        "message": "Some upload parts are missing",
                    },
                )

            current = await db.get_upload(uid)
            if (
                not current
                or str(current.get("state") or "") != "completing"
                or current.get("claim_token") != claim_token
            ):
                return await _handle_lost_completion_claim(
                    uid,
                    normalized_sha=normalized_sha,
                    assembled_in_this_attempt=False,
                    had_prior_claim=True,
                )

            numbered = [(n, str(by_num[n]["etag"])) for n in range(1, part_count + 1)]
            completed = await asyncio.to_thread(
                storage.complete_multipart_upload,
                object_key,
                store_upload_id,
                numbered,
            )
            if completed:
                assembled_here = True
            else:
                held_size = await asyncio.to_thread(storage.object_size, object_key)
                if held_size != expected_total:
                    reopened = await db.reopen_uploading(uid, claim_token=claim_token)
                    if reopened is None:
                        return await _handle_lost_completion_claim(
                            uid,
                            normalized_sha=normalized_sha,
                            assembled_in_this_attempt=assembled_here,
                            had_prior_claim=True,
                        )
                    raise HTTPException(
                        status_code=503,
                        detail="Could not finalize upload. Please retry.",
                    )

            current = await db.get_upload(uid)
            if (
                not current
                or str(current.get("state") or "") != "completing"
                or current.get("claim_token") != claim_token
            ):
                return await _handle_lost_completion_claim(
                    uid,
                    normalized_sha=normalized_sha,
                    assembled_in_this_attempt=assembled_here,
                    had_prior_claim=True,
                )

        verified = await asyncio.to_thread(
            storage.compute_stored_object_digest, object_key
        )
        if verified is None:
            reopened = await db.reopen_uploading(uid, claim_token=claim_token)
            if reopened is None:
                return await _handle_lost_completion_claim(
                    uid,
                    normalized_sha=normalized_sha,
                    assembled_in_this_attempt=assembled_here,
                    had_prior_claim=True,
                )
            raise HTTPException(
                status_code=503,
                detail="Could not verify uploaded file. Please retry.",
            )

        actual_size, actual_sha256 = verified
        want_sha = claimed.get("expected_sha256")
        if actual_size != expected_total or actual_size > MAX_CHAT_UPLOAD_BYTES:
            failed_row = await db.mark_failed(
                uid,
                claim_token=claim_token,
                error="Assembled file size did not match declared size",
            )
            if failed_row is None:
                return await _handle_lost_completion_claim(
                    uid,
                    normalized_sha=normalized_sha,
                    assembled_in_this_attempt=assembled_here,
                    had_prior_claim=True,
                )
            await _cleanup_storage_objects(failed_row)
            raise HTTPException(
                status_code=400,
                detail="Uploaded file size mismatch",
            )
        if want_sha and not hmac.compare_digest(actual_sha256, str(want_sha)):
            failed_row = await db.mark_failed(
                uid,
                claim_token=claim_token,
                error="Assembled file checksum mismatch",
            )
            if failed_row is None:
                return await _handle_lost_completion_claim(
                    uid,
                    normalized_sha=normalized_sha,
                    assembled_in_this_attempt=assembled_here,
                    had_prior_claim=True,
                )
            await _cleanup_storage_objects(failed_row)
            raise HTTPException(
                status_code=400,
                detail="Uploaded file checksum mismatch",
            )

        ready_row = await db.mark_ready(
            uid,
            claim_token=claim_token,
            actual_sha256=actual_sha256,
            ready_ttl=READY_UNUSED_TTL,
        )
        if ready_row is None:
            return await _handle_lost_completion_claim(
                uid,
                normalized_sha=normalized_sha,
                assembled_in_this_attempt=assembled_here,
                had_prior_claim=True,
            )
        return _serialize_upload_row(ready_row)
    except HTTPException:
        raise
    except Exception:
        reopened = await db.reopen_uploading(uid, claim_token=claim_token)
        if reopened is None:
            latest = await db.get_upload(uid)
            if latest and str(latest.get("state") or "") != "uploading":
                return await _handle_lost_completion_claim(
                    uid,
                    normalized_sha=normalized_sha,
                    assembled_in_this_attempt=assembled_here,
                    had_prior_claim=True,
                )
        raise


async def _cleanup_storage_objects(
    row: dict[str, Any],
    *,
    claim_token: str | None = None,
    mark_cleaned_on_success: bool = True,
) -> bool:
    uid = str(row.get("upload_id") or "")
    row_state = str(row.get("state") or "")
    if not uid or row_state not in ("aborted", "failed"):
        logger.warning(
            "Refusing storage cleanup for non-terminal chat upload %r (state=%r)",
            uid,
            row_state,
        )
        return False

    object_key = str(row.get("object_key") or "")
    store_upload_id = str(row.get("store_upload_id") or "")
    if not storage.is_chat_upload_key(object_key):
        logger.error("Skipping cleanup of non-chat-upload key %r", object_key)
        return False

    # Re-verify durable terminal state right before touching object storage.
    fresh = await db.get_upload(uid)
    if not fresh or str(fresh.get("state") or "") not in ("aborted", "failed"):
        logger.warning(
            "Skipping storage cleanup for chat upload %s; durable state is %r",
            uid,
            fresh.get("state") if fresh else None,
        )
        return False
    if claim_token is not None and fresh.get("claim_token") != claim_token:
        logger.info(
            "Skipping storage cleanup for chat upload %s; cleanup claim token changed",
            uid,
        )
        return False

    aborted = True
    try:
        if store_upload_id:
            aborted = await asyncio.to_thread(
                storage.abort_multipart_upload, object_key, store_upload_id
            )
        deleted = await asyncio.to_thread(storage.delete_object, object_key)
    except Exception as exc:
        logger.warning(
            "Storage cleanup error for chat upload %s (%s): %s",
            uid,
            object_key,
            exc,
        )
        return False
    if not (aborted and deleted):
        return False

    if not mark_cleaned_on_success:
        return True

    if claim_token is not None:
        return await db.mark_cleaned(uid, claim_token=claim_token)

    if fresh.get("cleaned_at") is not None:
        return True
    return await db.mark_cleaned(uid)


async def cancel_chat_upload(*, upload_id: str, user_id: str) -> dict[str, Any]:
    """Idempotently cancel an upload and remove temporary multipart parts/object."""
    _ensure_feature_ready()
    row = await _require_owned_upload(upload_id, user_id)
    uid = str(row["upload_id"])

    if row["state"] == "aborted":
        if row.get("cleaned_at") is None:
            await _cleanup_storage_objects(row, mark_cleaned_on_success=True)
        return {"upload_id": uid, "state": "aborted"}

    if row["state"] == "ready" and row.get("used_at") is not None:
        raise HTTPException(
            status_code=409,
            detail="Attachment has already been sent in a conversation",
        )

    aborted = await db.abort_upload(uid, user_id=user_id)
    if aborted is None:
        latest = await db.get_upload(uid)
        if latest and latest["state"] == "aborted":
            if latest.get("cleaned_at") is None:
                await _cleanup_storage_objects(latest, mark_cleaned_on_success=True)
            return {"upload_id": uid, "state": "aborted"}
        raise HTTPException(
            status_code=409,
            detail="Attachment can no longer be cancelled",
        )

    # When an in-flight completion worker held 'completing', delete visible parts/objects
    # immediately while leaving cleaned_at unset so either the exiting completion worker
    # or the background sweeper cleans any late-assembled object and stamps cleaned_at.
    had_completing = bool(aborted.get("had_completing"))
    await _cleanup_storage_objects(
        aborted, mark_cleaned_on_success=not had_completing
    )
    return {"upload_id": uid, "state": "aborted"}


# ---------------------------------------------------------------------------
# Chat request validation, metadata & sandbox materialization
# ---------------------------------------------------------------------------


_INLINE_MIME_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "text/csv": ".csv",
    "application/json": ".json",
}


def extract_chat_upload_contexts(
    additional_context: Sequence[Any] | None,
) -> list[dict[str, Any]]:
    """Extract normalized ``chat_upload`` descriptors from ``additional_context``."""
    if not additional_context:
        return []
    extracted: list[dict[str, Any]] = []
    for item in additional_context:
        if isinstance(item, dict):
            if item.get("type") == "chat_upload":
                extracted.append(
                    {
                        "type": "chat_upload",
                        "upload_id": str(item.get("upload_id") or "").strip(),
                        "name": item.get("name"),
                        "mime_type": item.get("mime_type"),
                        "size": item.get("size"),
                        "source_kind": item.get("source_kind"),
                    }
                )
        elif getattr(item, "type", None) == "chat_upload":
            extracted.append(
                {
                    "type": "chat_upload",
                    "upload_id": str(getattr(item, "upload_id", "") or "").strip(),
                    "name": getattr(item, "name", None),
                    "mime_type": getattr(item, "mime_type", None),
                    "size": getattr(item, "size", None),
                    "source_kind": getattr(item, "source_kind", None),
                }
            )
    return extracted


def has_any_attachment_contexts(additional_context: Sequence[Any] | None) -> bool:
    """True when ``additional_context`` carries any inline or ``chat_upload`` attachment."""
    if not additional_context:
        return False
    for item in additional_context:
        item_type = (
            item.get("type") if isinstance(item, dict) else getattr(item, "type", None)
        )
        if item_type in ("image", "pdf", "file", "chat_upload"):
            return True
    return False


def _decode_inline_data_url(data_url: str, *, fallback_type: str) -> tuple[bytes, str]:
    """Validate and decode an inline base64 data URL into ``(raw_bytes, mime_type)``."""
    raw_url = str(data_url or "").strip()
    header, sep, b64_payload = raw_url.partition(",")
    if not sep or not header.startswith("data:") or ";base64" not in header:
        raise HTTPException(status_code=400, detail="Malformed attachment data URL")
    mime_part = header[len("data:") :].split(";", 1)[0].strip().lower()
    if not mime_part:
        mime_part = (
            "application/pdf"
            if fallback_type == "pdf"
            else "image/png"
            if fallback_type == "image"
            else "application/octet-stream"
        )
    try:
        decoded = base64.b64decode(b64_payload.strip(), validate=True)
    except Exception as exc:
        raise HTTPException(
            status_code=400, detail="Invalid base64 attachment payload"
        ) from exc
    if len(decoded) <= 0:
        raise HTTPException(status_code=400, detail="Empty attachment is not allowed")
    if len(decoded) > MAX_INLINE_FILE_BYTES:
        raise HTTPException(
            status_code=413,
            detail="Inline attachment exceeds the 30 MB inline limit",
        )
    return decoded, mime_part[:120]


class SteerAttachmentTransientError(RuntimeError):
    """Retryable failure while materializing a steered chat upload."""


class SteerAttachmentPermanentError(Exception):
    """Non-retryable failure (revoked access, deleted upload, invalid reference) on a steered chat upload."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def chat_upload_claim_key(
    *, request_key: str | None = None, run_id: str | None = None
) -> str:
    """Provisional claim token scoped to a single send invocation."""
    clean_req = str(request_key or "").strip()
    clean_run = str(run_id or "").strip()
    if clean_req and clean_run:
        return f"req:{clean_req}:{clean_run}"
    if clean_req:
        return f"req:{clean_req}"
    if clean_run:
        return f"run:{clean_run}"
    return f"ephemeral:{uuid.uuid4()}"


def _canonical_workspace_id(user_id: str, workspace_id: str | None) -> str:
    raw_ws = str(workspace_id or "").strip()
    if not raw_ws or raw_ws.lower() == "home":
        return get_home_workspace_id(str(user_id).strip())
    return _validate_uuid(raw_ws, field_name="workspace_id")


def _row_to_history_attachment(row: dict[str, Any]) -> dict[str, Any]:
    mime = str(row["mime_type"])
    att_type = (
        "pdf"
        if mime == "application/pdf"
        else "image"
        if mime.startswith("image/")
        else "file"
    )
    return {
        "name": str(row["filename"]),
        "type": att_type,
        "mime_type": mime,
        "size": int(row["size_bytes"]),
        "status": "uploaded",
        "upload_id": str(row["upload_id"]),
    }


# DALTON-HOOK(chat-large-upload): resolve and validate upstream staged chat_attachments rows by attachment_id
def _context_field(item: Any, field: str, default: Any = None) -> Any:
    return (
        item.get(field, default)
        if isinstance(item, dict)
        else getattr(item, field, default)
    )


def _validate_staged_attachment_row(
    row: Mapping[str, Any] | None,
    *,
    user_id: str,
    now_utc: datetime,
) -> int:
    if row is None or str(row["user_id"]) != str(user_id):
        raise HTTPException(status_code=404, detail="Attachment not found")
    state = str(row["state"])
    exp = _as_utc(row.get("expires_at"))
    effective_state = shown_state(state, exp) if exp is not None else state
    if effective_state == "uploading":
        raise HTTPException(
            status_code=409,
            detail="Attachment is still uploading. Wait for it to finish before sending.",
        )
    if (
        effective_state != "ready"
        or row.get("cleaned_at") is not None
        or not (row.get("has_content") or row.get("object_key"))
    ):
        raise HTTPException(
            status_code=409,
            detail=chat_attachments_svc.ATTACHMENT_ENDED,
        )
    ready_at = _as_utc(row.get("ready_at"))
    if (
        row.get("sent_at") is None
        and ready_at is not None
        and ready_at + chat_attachments_svc.UNSENT_TTL <= now_utc
    ):
        raise HTTPException(
            status_code=409,
            detail=chat_attachments_svc.ATTACHMENT_ENDED,
        )
    size = int(row["size"])
    if size < 0:
        raise HTTPException(status_code=400, detail="Invalid attachment size")
    return size


# DALTON-HOOK(chat-large-upload): request-scoped cache so ChatUploadSendScope and steer staging
# reuse pre-stream _validate_attachment_batch results (including staged chat_attachments rows).
_PREVALIDATED_BATCH_CACHE: ContextVar[dict[tuple[Any, ...], dict[str, Any]] | None] = (
    ContextVar("_PREVALIDATED_BATCH_CACHE", default=None)
)
_PREVALIDATED_CACHE_MAX_ENTRIES = 8


def _batch_signature(additional_context: Sequence[Any] | None) -> tuple[Any, ...]:
    sig: list[Any] = []
    for item in additional_context or ():
        item_type = str(_context_field(item, "type") or "")
        if item_type in ("image", "pdf", "file"):
            att_id = _context_field(item, "attachment_id")
            data = _context_field(item, "data", "") or ""
            desc = _context_field(item, "description")
            data_digest = (
                hashlib.sha256(
                    str(data).encode("utf-8", errors="surrogatepass")
                ).hexdigest()
                if data
                else ""
            )
            sig.append(
                (
                    item_type,
                    str(att_id) if att_id is not None else None,
                    data_digest,
                    str(desc) if desc is not None else None,
                )
            )
        elif item_type == "chat_upload":
            sig.append(
                (
                    "chat_upload",
                    str(_context_field(item, "upload_id") or ""),
                    str(_context_field(item, "name") or ""),
                    _context_field(item, "size"),
                )
            )
        else:
            sig.append((item_type,))
    return tuple(sig)


def _get_cached_batch_validation(
    *,
    claim_key: str | None,
    user_id: str,
    workspace_id: str,
    is_existing_colleague_thread: bool,
    additional_context: Sequence[Any] | None,
) -> dict[str, Any] | None:
    key = str(claim_key or "").strip()
    if not key or key.startswith("ephemeral:"):
        return None
    cache = _PREVALIDATED_BATCH_CACHE.get()
    if not cache:
        return None
    entry = cache.get(
        (
            key,
            str(user_id),
            bool(is_existing_colleague_thread),
            _batch_signature(additional_context),
        )
    )
    if entry is None:
        return None
    ws_str = str(workspace_id or "")
    allowed_ws = {entry["raw_ws"]}
    if entry["canonical_ws"]:
        allowed_ws.add(entry["canonical_ws"])
    if ws_str not in allowed_ws:
        return None
    return entry


def _store_cached_batch_validation(
    *,
    claim_key: str | None,
    user_id: str,
    workspace_id: str,
    is_existing_colleague_thread: bool,
    additional_context: Sequence[Any] | None,
    canonical_ws: str,
    upload_ids: list[str],
    verified_rows: list[dict[str, Any]],
    staged_rows_by_id: dict[str, Mapping[str, Any]],
) -> None:
    key = str(claim_key or "").strip()
    if not key or key.startswith("ephemeral:"):
        return
    existing = _PREVALIDATED_BATCH_CACHE.get() or {}
    items = list(existing.items())
    cache_key = (
        key,
        str(user_id),
        bool(is_existing_colleague_thread),
        _batch_signature(additional_context),
    )
    items = [(k, v) for k, v in items if k != cache_key]
    if len(items) >= _PREVALIDATED_CACHE_MAX_ENTRIES:
        items = items[-(_PREVALIDATED_CACHE_MAX_ENTRIES - 1) :]
    items.append(
        (
            cache_key,
            {
                "raw_ws": str(workspace_id or ""),
                "canonical_ws": canonical_ws,
                "upload_ids": list(upload_ids),
                "verified_rows": list(verified_rows),
                "staged_rows_by_id": dict(staged_rows_by_id),
            },
        )
    )
    _PREVALIDATED_BATCH_CACHE.set(dict(items))


def _evict_cached_batch_validation(claim_key: str | None) -> None:
    key = str(claim_key or "").strip()
    cache = _PREVALIDATED_BATCH_CACHE.get()
    if not key or not cache:
        return
    filtered = {k: v for k, v in cache.items() if k[0] != key}
    _PREVALIDATED_BATCH_CACHE.set(filtered or None)


async def _validate_attachment_batch(
    additional_context: Sequence[Any] | None,
    *,
    user_id: str,
    workspace_id: str,
    is_existing_colleague_thread: bool = False,
    claim_key: str | None = None,
    staged_rows_out: dict[str, Mapping[str, Any]] | None = None,
) -> tuple[str, list[str], list[dict[str, Any]]]:
    """Validate the entire inline + ``chat_upload`` batch before mutating any DB state."""
    if not additional_context:
        return "", [], []

    cached = _get_cached_batch_validation(
        claim_key=claim_key,
        user_id=user_id,
        workspace_id=workspace_id,
        is_existing_colleague_thread=is_existing_colleague_thread,
        additional_context=additional_context,
    )
    if cached is not None:
        if staged_rows_out is not None:
            staged_rows_out.update(cached["staged_rows_by_id"])
        return (
            cached["canonical_ws"],
            list(cached["upload_ids"]),
            list(cached["verified_rows"]),
        )

    # DALTON-HOOK(chat-large-upload): check total attachment count BEFORE any DB query,
    # then fetch all staged attachment_id rows in a single batch call.
    multimodal_items = [
        item
        for item in additional_context
        if _context_field(item, "type") in ("image", "pdf", "file")
    ]
    upload_items = extract_chat_upload_contexts(additional_context)
    total_attachments = len(multimodal_items) + len(upload_items)
    if total_attachments > MAX_MESSAGE_ATTACHMENTS:
        raise HTTPException(
            status_code=400,
            detail=f"At most {MAX_MESSAGE_ATTACHMENTS} attachments are allowed per message",
        )

    inline_bytes = 0
    staged_refs: list[str] = []
    for item in multimodal_items:
        item_type = _context_field(item, "type")
        raw_attachment_id = _context_field(item, "attachment_id")
        data_url = _context_field(item, "data", "") or ""
        if raw_attachment_id is not None and data_url:
            raise HTTPException(
                status_code=400,
                detail="Attachment cannot specify both data and attachment_id",
            )
        if raw_attachment_id is not None:
            staged_refs.append(
                _validate_uuid(str(raw_attachment_id), field_name="attachment_id")
            )
        else:
            decoded = data_url_decoded_size(str(data_url))
            if decoded <= 0:
                raise HTTPException(
                    status_code=400, detail="Empty attachment is not allowed"
                )
            if decoded > MAX_INLINE_FILE_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail="Inline attachment exceeds the 30 MB inline limit",
                )
            _decode_inline_data_url(str(data_url), fallback_type=str(item_type))
            inline_bytes += decoded
            if inline_bytes > MAX_INLINE_TOTAL_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail="Inline attachments exceed the 60 MB total inline limit",
                )

    staged_rows_by_id: dict[str, Mapping[str, Any]] = {}
    if staged_refs:
        unique_staged_ids = list(dict.fromkeys(staged_refs))
        fetched = await chat_attachments_db.get_attachments_by_ids(unique_staged_ids)
        staged_rows_by_id.update(fetched)
        now_utc = datetime.now(timezone.utc)
        takes_large: bool | None = None
        for att_id in staged_refs:
            row = staged_rows_by_id.get(att_id)
            size = _validate_staged_attachment_row(
                row, user_id=user_id, now_utc=now_utc
            )
            if size > RELAY_MAX_BYTES and workspace_id:
                if takes_large is None:
                    takes_large = await chat_attachments_svc.computer_takes_large(
                        user_id, str(workspace_id)
                    )
                if not takes_large:
                    raise HTTPException(
                        status_code=413,
                        detail=chat_attachments_svc._too_large_for_computer(size),
                    )
            inline_bytes += size
            if inline_bytes > MAX_INLINE_TOTAL_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail="Inline attachments exceed the 60 MB total inline limit",
                )

    if inline_bytes > MAX_TOTAL_MESSAGE_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail="Attachments exceed the per-message total size limit",
        )

    if not upload_items:
        if staged_rows_out is not None:
            staged_rows_out.update(staged_rows_by_id)
        _store_cached_batch_validation(
            claim_key=claim_key,
            user_id=user_id,
            workspace_id=workspace_id,
            is_existing_colleague_thread=is_existing_colleague_thread,
            additional_context=additional_context,
            canonical_ws="",
            upload_ids=[],
            verified_rows=[],
            staged_rows_by_id=staged_rows_by_id,
        )
        return "", [], []

    _ensure_feature_ready()
    canonical_ws = await resolve_and_verify_upload_workspace(
        user_id,
        workspace_id,
        is_existing_colleague_thread=is_existing_colleague_thread,
    )

    upload_ids = [
        _validate_uuid(u["upload_id"], field_name="upload_id") for u in upload_items
    ]
    rows_by_id = await db.get_uploads_by_ids(upload_ids)
    now_utc = datetime.now(timezone.utc)

    verified_rows: list[dict[str, Any]] = []
    total_bytes = inline_bytes
    for uid in upload_ids:
        row = rows_by_id.get(uid)
        if not row:
            raise HTTPException(status_code=404, detail="Uploaded attachment not found")
        if str(row["user_id"]) != str(user_id):
            raise HTTPException(status_code=403, detail="Forbidden")
        if str(row["workspace_id"]) != str(canonical_ws):
            raise HTTPException(
                status_code=403,
                detail="Attachment belongs to a different workspace",
            )
        if not storage.is_chat_upload_key_for_workspace(
            str(row.get("object_key") or ""), canonical_ws
        ):
            raise HTTPException(
                status_code=403,
                detail="Attachment storage key does not match workspace",
            )
        state = str(row["state"])
        if state in ("uploading", "completing"):
            raise HTTPException(
                status_code=409,
                detail="Attachment is still uploading. Wait for it to finish before sending.",
            )
        if (
            state != "ready"
            or row.get("cleaned_at") is not None
            or str(row.get("error") or "") == "explicit_delete_pending"
        ):
            raise HTTPException(
                status_code=410,
                detail="Attachment has expired or was removed",
            )
        exp = _as_utc(row.get("expires_at"))
        if (
            row.get("used_at") is None
            and (exp is None or exp <= now_utc)
            and not _has_live_provisional_claim(row, now_utc)
        ):
            raise HTTPException(
                status_code=410,
                detail="Attachment has expired or was removed",
            )

        size = int(row["size_bytes"])
        if size <= 0 or size > MAX_CHAT_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413, detail="Attachment exceeds the 200 MB limit"
            )
        total_bytes += size
        if total_bytes > MAX_TOTAL_MESSAGE_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail="Attachments exceed the per-message total size limit",
            )
        verified_rows.append(row)

    if staged_rows_out is not None:
        staged_rows_out.update(staged_rows_by_id)
    _store_cached_batch_validation(
        claim_key=claim_key,
        user_id=user_id,
        workspace_id=workspace_id,
        is_existing_colleague_thread=is_existing_colleague_thread,
        additional_context=additional_context,
        canonical_ws=canonical_ws,
        upload_ids=upload_ids,
        verified_rows=verified_rows,
        staged_rows_by_id=staged_rows_by_id,
    )
    return canonical_ws, upload_ids, verified_rows


async def _stage_single_bytes_attachment(
    *,
    raw_bytes: bytes,
    mime_type: str,
    raw_name: str,
    user_id: str,
    canonical_ws: str,
) -> dict[str, Any]:
    """Persist one validated byte payload into ``chat-uploads/`` + ``ready`` ledger row."""
    # DALTON-HOOK(chat-large-upload): shared helper for staging inline data and upstream attachments on steers
    display_name, safe_name = sanitize_chat_upload_filename(raw_name)

    size_bytes = len(raw_bytes)
    expected_sha = hashlib.sha256(raw_bytes).hexdigest()
    upload_id = str(uuid.uuid4())
    part_size = CHAT_UPLOAD_PART_SIZE
    part_count = max(1, math.ceil(size_bytes / part_size))
    object_key = storage.build_chat_upload_key(canonical_ws, upload_id, safe_name)

    # DALTON-HOOK(chat-large-upload): settle open_multipart_upload and abort created sid on cancel
    async def _cleanup_untracked_multipart(sid: str | None) -> None:
        if not sid:
            return
        await _run_in_thread_until_settled(
            storage.abort_multipart_upload,
            object_key,
            sid,
        )
        await _run_in_thread_until_settled(storage.delete_object, object_key)

    store_upload_id = await _await_task_until_settled(
        asyncio.create_task(
            asyncio.to_thread(
                storage.open_multipart_upload,
                object_key,
                content_type=mime_type,
            )
        ),
        on_cancelled_result=_cleanup_untracked_multipart,
    )
    if not store_upload_id:
        raise _TransientAttachmentStorageError(
            detail="Could not stage inline attachment. Please try again.",
        )

    row_created = False
    claim_token: str | None = None
    try:
        row = await db.create_upload_guarded(
            upload_id=upload_id,
            user_id=user_id,
            workspace_id=canonical_ws,
            filename=display_name,
            safe_filename=safe_name,
            mime_type=mime_type,
            size_bytes=size_bytes,
            part_size=part_size,
            part_count=part_count,
            object_key=object_key,
            store_upload_id=store_upload_id,
            expected_sha256=expected_sha,
            ttl=UPLOADING_TTL,
            max_active_uploads=MAX_ACTIVE_USER_UPLOADS + MAX_MESSAGE_ATTACHMENTS,
            max_active_bytes=MAX_ACTIVE_USER_UPLOAD_BYTES + MAX_INLINE_TOTAL_BYTES,
        )
        if row is None:
            raise HTTPException(
                status_code=429,
                detail="Too many uploads in progress. Wait for current uploads to finish or remove one.",
            )
        row_created = True

        ordered_parts: list[tuple[int, str]] = []
        for idx in range(part_count):
            part_num = idx + 1
            chunk = raw_bytes[idx * part_size : (idx + 1) * part_size]
            part_sha = hashlib.sha256(chunk).hexdigest()
            # DALTON-HOOK(chat-large-upload): await thread settlement and preserve transient 503 recovery marker
            etag = await _run_in_thread_until_settled(
                storage.upload_part_bytes,
                object_key,
                store_upload_id,
                part_number=part_num,
                data=chunk,
            )
            if not etag:
                raise _TransientAttachmentStorageError(
                    detail="Failed to stage inline attachment part. Please retry.",
                )
            updated = await db.record_uploaded_part(
                upload_id,
                part_number=part_num,
                etag=etag,
                size_bytes=len(chunk),
                sha256=part_sha,
            )
            if updated is None:
                raise _TransientAttachmentStorageError(
                    detail="Failed to record staged inline attachment part.",
                )
            ordered_parts.append((part_num, etag))

        claimed = await db.claim_complete(
            upload_id,
            lease=COMPLETE_LEASE,
            expected_sha256=expected_sha,
        )
        if claimed is None:
            raise _TransientAttachmentStorageError(
                detail="Failed to finalize staged inline attachment.",
            )
        claim_token = str(claimed.get("claim_token") or "")

        completed = await _run_in_thread_until_settled(
            storage.complete_multipart_upload,
            object_key,
            store_upload_id,
            ordered_parts,
        )
        if not completed:
            raise _TransientAttachmentStorageError(
                detail="Failed to assemble staged inline attachment.",
            )

        digest = await _run_in_thread_until_settled(
            storage.compute_stored_object_digest,
            object_key,
        )
        if digest is None:
            raise _TransientAttachmentStorageError(
                detail="Failed to verify staged inline attachment.",
            )
        actual_size, actual_sha = digest
        if actual_size != size_bytes or not hmac.compare_digest(
            actual_sha, expected_sha
        ):
            raise _TransientAttachmentStorageError(
                detail="Staged inline attachment verification mismatch.",
            )

        ready_row = await db.mark_ready(
            upload_id,
            actual_sha256=actual_sha,
            ready_ttl=READY_UNUSED_TTL,
            claim_token=claim_token,
        )
        if ready_row is None:
            raise _TransientAttachmentStorageError(
                detail="Failed to mark staged inline attachment ready.",
            )
        return ready_row
    except BaseException:
        try:
            if row_created:
                if claim_token:
                    failed_row = await db.mark_failed(
                        upload_id,
                        claim_token=claim_token,
                        error="Inline attachment staging failed",
                    )
                    if failed_row is not None:
                        await _cleanup_storage_objects(
                            failed_row, mark_cleaned_on_success=True
                        )
                else:
                    aborted = await db.abort_upload(upload_id, user_id=user_id)
                    if aborted is not None:
                        await _cleanup_storage_objects(
                            aborted, mark_cleaned_on_success=True
                        )
            else:
                await _cleanup_untracked_multipart(store_upload_id)
        except Exception:
            logger.warning(
                "Cleanup after failed inline steer staging failed for %s",
                upload_id,
                exc_info=True,
            )
        raise


async def _stage_single_inline_attachment(
    *,
    data_url: str,
    description: str | None,
    fallback_type: str,
    user_id: str,
    canonical_ws: str,
) -> dict[str, Any]:
    """Persist one validated inline attachment into ``chat-uploads/`` + ``ready`` ledger row."""
    raw_bytes, mime_type = _decode_inline_data_url(
        data_url, fallback_type=fallback_type
    )
    raw_name = str(description or "").strip() or fallback_type
    if "." not in posixpath.basename(raw_name.replace("\\", "/")):
        raw_name = f"{raw_name}{_INLINE_MIME_EXT.get(mime_type, '')}"
    return await _stage_single_bytes_attachment(
        raw_bytes=raw_bytes,
        mime_type=mime_type,
        raw_name=raw_name,
        user_id=user_id,
        canonical_ws=canonical_ws,
    )


# DALTON-HOOK(chat-large-upload): distinguish missing upstream objects (409) from transient
# object-store failures (503) and enforce held_bytes_budget while re-staging steers.
_MISSING_OBJECT_CODES = frozenset({"404", "NoSuchKey", "NotFound"})


def _is_missing_object_error(exc: BaseException) -> bool:
    if getattr(exc, "status_code", None) == 404:
        return True
    response = getattr(exc, "response", None)
    if isinstance(response, Mapping):
        err = response.get("Error") or {}
        code = str(err.get("Code") or "")
        http_status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        if code in _MISSING_OBJECT_CODES or http_status == 404:
            return True
    return False


def _probe_upstream_object_missing(object_key: str) -> bool:
    """Return True only when object storage confirms the object is absent."""
    import src.utils.storage as upstream_storage

    provider = upstream_storage.get_provider_id()
    if provider == "oss":
        from src.utils.storage import oss_uploader

        client = oss_uploader.get_oss_client()
        client.head_object(
            oss_uploader.oss.HeadObjectRequest(
                bucket=oss_uploader.OSSConfig.BUCKET_NAME,
                key=oss_uploader.full_key(object_key),
            )
        )
        return False
    if provider != "none":
        from src.utils.storage import s3_compatible

        client = s3_compatible._get_client()
        client.head_object(
            Bucket=s3_compatible.StorageConfig.BUCKET_NAME,
            Key=object_key,
        )
        return False
    return not bool(upstream_storage.does_object_exist(object_key))


_T = TypeVar("_T")


# DALTON-HOOK(chat-large-upload): transient object-store failure stays an HTTP 503 for
# direct routes while carrying an explicit marker for classify_error() on SSE steer turns.
class _TransientAttachmentStorageError(HTTPException):
    is_transient_storage_error = True

    def __init__(
        self,
        detail: str = "Temporarily unable to read attachment from storage. Please retry.",
    ) -> None:
        super().__init__(status_code=503, detail=detail)


# DALTON-HOOK(chat-large-upload): keep blocking object calls inside held_bytes_budget and run cancel cleanup after settlement
async def _await_task_until_settled(
    task: asyncio.Task[_T],
    *,
    on_cancelled_result: Callable[[_T], Awaitable[None]] | None = None,
) -> _T:
    """Await ``task`` to completion before propagating ``CancelledError``."""
    cancelled_exc: asyncio.CancelledError | None = None
    has_result = False
    result: Any = None
    try:
        while True:
            try:
                result = await asyncio.shield(task)
                has_result = True
                break
            except asyncio.CancelledError as exc:
                if cancelled_exc is None:
                    cancelled_exc = exc
                if task.done():
                    if not task.cancelled():
                        if task.exception() is not None:
                            raise cancelled_exc
                        result = task.result()
                        has_result = True
                    break
    finally:
        if task.done() and not task.cancelled():
            task.exception()
    if cancelled_exc is not None:
        if has_result and on_cancelled_result is not None:
            cleanup_task = asyncio.create_task(on_cancelled_result(result))
            try:
                await _await_task_until_settled(cleanup_task)
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.warning(
                    "Post-cancel cleanup failed after task settled",
                    exc_info=True,
                )
        result = None
        # DALTON-HOOK(chat-large-upload): the finished task holds the thread's
        # return value, and this frame stays reachable from the traceback, so
        # drop it before raising or the bytes outlive the released budget.
        task = None  # type: ignore[assignment]
        raise cancelled_exc
    return result


async def _run_in_thread_until_settled(
    fn: Callable[..., _T],
    /,
    *args: Any,
    **kwargs: Any,
) -> _T:
    """Run ``fn`` in a worker thread, awaiting settlement before raising ``CancelledError``."""
    return await _await_task_until_settled(
        asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    )


async def _read_upstream_object_bytes(object_key: str) -> bytes:
    """Read upstream attachment object bytes; 409 when absent, 503 on transient store errors."""
    from src.dalton.share_media import candidate_upstream_keys

    def _read() -> bytes | None:
        for cand in candidate_upstream_keys(object_key):
            try:
                raw = get_upstream_attachment_bytes(cand)
            except Exception as exc:
                if _is_missing_object_error(exc):
                    continue
                raise _TransientAttachmentStorageError() from exc
            if raw is not None:
                return raw
        return None

    raw_bytes = await _run_in_thread_until_settled(_read)
    if raw_bytes is not None:
        return raw_bytes

    def _confirm_missing() -> bool:
        try:
            return _probe_upstream_object_missing(object_key)
        except Exception as exc:
            if _is_missing_object_error(exc):
                return True
            raise _TransientAttachmentStorageError() from exc

    if not await _run_in_thread_until_settled(_confirm_missing):
        raise _TransientAttachmentStorageError()
    raise HTTPException(
        status_code=409,
        detail=chat_attachments_svc.ATTACHMENT_ENDED,
    )


async def _stage_single_upstream_attachment(
    *,
    attachment_id: str,
    description: str | None,
    fallback_type: str,
    user_id: str,
    canonical_ws: str,
    att_row: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist one upstream staged ``chat_attachments`` row into ``chat-uploads/`` for steering."""
    att_id = _validate_uuid(attachment_id, field_name="attachment_id")
    if att_row is None:
        att_row = await chat_attachments_db.get_attachment(att_id)
    _validate_staged_attachment_row(
        att_row, user_id=user_id, now_utc=datetime.now(timezone.utc)
    )
    assert att_row is not None
    expected_size = max(0, int(att_row.get("size") or 0))
    async with held_bytes_budget().hold(expected_size):
        raw_bytes: bytes | None = None
        try:
            if att_row.get("has_content"):
                raw_bytes = await chat_attachments_db.get_content(att_id)
                if raw_bytes is None:
                    raise HTTPException(
                        status_code=409,
                        detail=chat_attachments_svc.ATTACHMENT_ENDED,
                    )
            elif att_row.get("object_key"):
                raw_bytes = await _read_upstream_object_bytes(str(att_row["object_key"]))
            if raw_bytes is None:
                raise HTTPException(
                    status_code=409,
                    detail=chat_attachments_svc.ATTACHMENT_ENDED,
                )
            if len(raw_bytes) <= 0:
                raise HTTPException(
                    status_code=400,
                    detail="Empty attachment cannot be staged for steering",
                )
            mime_type = (
                str(att_row.get("mime_type") or "").strip().lower()
                or (
                    "application/pdf"
                    if fallback_type == "pdf"
                    else "image/png"
                    if fallback_type == "image"
                    else "application/octet-stream"
                )
            )[:120]
            raw_name = (
                str(description or "").strip()
                or str(att_row.get("name") or "").strip()
                or fallback_type
            )
            if "." not in posixpath.basename(raw_name.replace("\\", "/")):
                raw_name = f"{raw_name}{_INLINE_MIME_EXT.get(mime_type, '')}"
            return await _stage_single_bytes_attachment(
                raw_bytes=raw_bytes,
                mime_type=mime_type,
                raw_name=raw_name,
                user_id=user_id,
                canonical_ws=canonical_ws,
            )
        finally:
            raw_bytes = None


async def cleanup_unaccepted_staged_uploads(
    staged_upload_ids: Sequence[str] | None,
    *,
    user_id: str,
    claim_key: str | None = None,
) -> None:
    """Release claims and immediately delete server-staged inline blobs when steer admission does not accept."""
    unique_ids = [str(uid).strip() for uid in dict.fromkeys(staged_upload_ids or ()) if uid]
    if not unique_ids or not user_id:
        return
    clean_key = str(claim_key or "").strip()
    if clean_key:
        try:
            await db.release_provisional_claims(
                user_id=user_id,
                claim_key=clean_key,
                upload_ids=unique_ids,
            )
        except Exception:
            logger.warning(
                "Releasing provisional claim %s on unaccepted staged uploads failed",
                clean_key,
                exc_info=True,
            )
    for uid in unique_ids:
        try:
            await cancel_chat_upload(upload_id=uid, user_id=user_id)
        except Exception:
            logger.warning(
                "Cleaning unaccepted staged inline upload %s failed",
                uid,
                exc_info=True,
            )


async def stage_request_attachments_for_steer(
    additional_context: Sequence[Any] | None,
    *,
    user_id: str,
    workspace_id: str,
    is_existing_colleague_thread: bool = False,
    claim_key: str | None = None,
    ttl: timedelta = PROVISIONAL_CLAIM_TTL,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Validate and stage all ordered steer attachments as object-backed ``chat_upload`` descriptors.

    Returns ``(ordered_chat_upload_contexts, newly_staged_inline_upload_ids)``.
    Any pre-acceptance failure aborts and deletes all newly staged inline objects while
    leaving caller-owned ``chat_upload`` rows intact.
    """
    if not has_any_attachment_contexts(additional_context):
        return [], []

    _ensure_feature_ready()
    canonical_ws = await resolve_and_verify_upload_workspace(
        user_id,
        workspace_id,
        is_existing_colleague_thread=is_existing_colleague_thread,
    )
    eff_key = str(claim_key or "").strip() or chat_upload_claim_key()
    staged_rows_by_id: dict[str, Mapping[str, Any]] = {}
    _, _, verified_existing_rows = await _validate_attachment_batch(
        additional_context,
        user_id=user_id,
        workspace_id=canonical_ws,
        is_existing_colleague_thread=is_existing_colleague_thread,
        claim_key=eff_key,
        staged_rows_out=staged_rows_by_id,
    )
    existing_by_id = {str(r["upload_id"]): r for r in verified_existing_rows}

    ordered_descriptors: list[dict[str, Any]] = []
    staged_inline_ids: list[str] = []

    try:
        for item in additional_context or ():
            item_type = (
                item.get("type")
                if isinstance(item, dict)
                else getattr(item, "type", None)
            )
            if item_type == "chat_upload":
                raw_uid = (
                    item.get("upload_id")
                    if isinstance(item, dict)
                    else getattr(item, "upload_id", "")
                )
                uid = _validate_uuid(str(raw_uid or ""), field_name="upload_id")
                row = existing_by_id[uid]
                src_kind = (
                    item.get("source_kind")
                    if isinstance(item, dict)
                    else getattr(item, "source_kind", None)
                ) or "chat_upload"
                ordered_descriptors.append(
                    {
                        "type": "chat_upload",
                        "upload_id": uid,
                        "name": str(row["filename"]),
                        "mime_type": str(row["mime_type"]),
                        "size": int(row["size_bytes"]),
                        "source_kind": src_kind,
                    }
                )
            elif item_type in ("image", "pdf", "file"):
                # DALTON-HOOK(chat-large-upload): support both upstream attachment_id and legacy inline data on steers
                raw_attachment_id = _context_field(item, "attachment_id")
                data_url = _context_field(item, "data", "") or ""
                desc = _context_field(item, "description")
                if raw_attachment_id is not None and not data_url:
                    norm_att_id = _validate_uuid(
                        str(raw_attachment_id), field_name="attachment_id"
                    )
                    staged_row = await _stage_single_upstream_attachment(
                        attachment_id=norm_att_id,
                        description=desc,
                        fallback_type=str(item_type),
                        user_id=user_id,
                        canonical_ws=canonical_ws,
                        att_row=staged_rows_by_id.get(norm_att_id),
                    )
                else:
                    staged_row = await _stage_single_inline_attachment(
                        data_url=str(data_url),
                        description=desc,
                        fallback_type=str(item_type),
                        user_id=user_id,
                        canonical_ws=canonical_ws,
                    )
                staged_uid = str(staged_row["upload_id"])
                staged_inline_ids.append(staged_uid)
                ordered_descriptors.append(
                    {
                        "type": "chat_upload",
                        "upload_id": staged_uid,
                        "name": str(staged_row["filename"]),
                        "mime_type": str(staged_row["mime_type"]),
                        "size": int(staged_row["size_bytes"]),
                        "source_kind": str(item_type),
                    }
                )

        all_ids = [d["upload_id"] for d in ordered_descriptors]
        if all_ids:
            claimed_by_id = await db.claim_provisional_batch(
                all_ids,
                user_id=user_id,
                workspace_id=canonical_ws,
                claim_key=eff_key,
                ttl=ttl,
            )
            if claimed_by_id is None:
                raise HTTPException(
                    status_code=410,
                    detail="Attachment has expired or was removed",
                )
    except BaseException:
        if staged_inline_ids:
            await asyncio.shield(
                cleanup_unaccepted_staged_uploads(
                    staged_inline_ids,
                    user_id=user_id,
                    claim_key=eff_key,
                )
            )
        raise

    return ordered_descriptors, staged_inline_ids


async def validate_and_claim_request_attachments(
    additional_context: Sequence[Any] | None,
    *,
    user_id: str,
    workspace_id: str,
    is_existing_colleague_thread: bool = False,
    claim_key: str | None = None,
    ttl: timedelta = PROVISIONAL_CLAIM_TTL,
) -> list[dict[str, Any]]:
    """Validate the full attachment batch first, then acquire a bounded provisional claim.

    Permanent retention (``used_at``, ``expires_at = NULL``) is deferred until
    durable run START or steer acceptance via :func:`confirm_request_chat_uploads`.
    """
    canonical_ws, upload_ids, _ = await _validate_attachment_batch(
        additional_context,
        user_id=user_id,
        workspace_id=workspace_id,
        is_existing_colleague_thread=is_existing_colleague_thread,
        claim_key=claim_key,
    )
    if not upload_ids:
        return []

    eff_key = str(claim_key or "").strip() or chat_upload_claim_key()
    claimed_by_id = await db.claim_provisional_batch(
        upload_ids,
        user_id=user_id,
        workspace_id=canonical_ws,
        claim_key=eff_key,
        ttl=ttl,
    )
    if claimed_by_id is None:
        raise HTTPException(
            status_code=410,
            detail="Attachment has expired or was removed",
        )
    return [claimed_by_id[uid] for uid in upload_ids]


async def confirm_request_chat_uploads(
    additional_context: Sequence[Any] | None,
    *,
    user_id: str,
    workspace_id: str,
    claim_key: str | None = None,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """Finalize permanent retention inside the durable START or steer admission transaction."""
    upload_items = extract_chat_upload_contexts(additional_context)
    if not upload_items:
        return []
    target_ws = _canonical_workspace_id(user_id, workspace_id)
    upload_ids = [
        _validate_uuid(u["upload_id"], field_name="upload_id") for u in upload_items
    ]
    confirmed = await db.confirm_provisional_claims(
        upload_ids,
        user_id=user_id,
        workspace_id=target_ws,
        claim_key=claim_key,
        conn=conn,
    )
    if confirmed is None:
        raise HTTPException(
            status_code=410,
            detail="Attachment has expired or was removed",
        )
    return [confirmed[uid] for uid in upload_ids]


async def release_request_chat_uploads(
    *,
    user_id: str,
    claim_key: str,
    request_key: str | None = None,
    additional_context: Sequence[Any] | None = None,
) -> int:
    """Release a provisional claim on rejection without altering durable retention."""
    upload_ids: list[str] | None = None
    if additional_context is not None:
        upload_items = extract_chat_upload_contexts(additional_context)
        if not upload_items:
            return 0
        parsed_ids: list[str] = []
        for item in upload_items:
            try:
                parsed_ids.append(_validate_uuid(item["upload_id"]))
            except HTTPException:
                continue
        if not parsed_ids:
            return 0
        upload_ids = parsed_ids
    return await db.release_provisional_claims(
        user_id=user_id,
        claim_key=claim_key,
        request_key=request_key,
        upload_ids=upload_ids,
    )


class ChatUploadSendScope:
    """Request-scoped provisional claim guard across chat turn/steer admission."""

    def __init__(
        self,
        *,
        additional_context: Sequence[Any] | None,
        user_id: str,
        workspace_id: str,
        request_key: str | None = None,
        run_id: str | None = None,
        claim_key: str | None = None,
        is_existing_colleague_thread: bool = False,
        preclaimed: bool = False,
    ) -> None:
        self.additional_context = additional_context
        self.user_id = str(user_id or "")
        self.workspace_id = str(workspace_id or "")
        self.request_key = request_key
        self.claim_key = str(claim_key or "").strip() or chat_upload_claim_key(
            request_key=request_key, run_id=run_id
        )
        self.is_existing_colleague_thread = is_existing_colleague_thread
        self._has_uploads = bool(extract_chat_upload_contexts(additional_context))
        self._claimed = bool(preclaimed and self._has_uploads)
        self._admitted = False

    async def __aenter__(self) -> "ChatUploadSendScope":
        if not self._claimed and self.additional_context:
            await validate_and_claim_request_attachments(
                self.additional_context,
                user_id=self.user_id,
                workspace_id=self.workspace_id,
                is_existing_colleague_thread=self.is_existing_colleague_thread,
                claim_key=self.claim_key,
            )
            self._claimed = self._has_uploads
        return self

    def mark_admitted(self) -> None:
        self._admitted = True

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        try:
            if self._has_uploads and not self._admitted and self.user_id:
                try:
                    await asyncio.shield(
                        release_request_chat_uploads(
                            user_id=self.user_id,
                            claim_key=self.claim_key,
                            request_key=self.request_key,
                            additional_context=self.additional_context,
                        )
                    )
                except Exception:
                    logger.warning(
                        "Releasing provisional chat upload claims failed for key %s",
                        self.claim_key,
                        exc_info=True,
                    )
        finally:
            _evict_cached_batch_validation(self.claim_key)
        return False


async def build_chat_upload_history_metadata(
    additional_context: Sequence[Any] | None,
    *,
    user_id: str | None = None,
    workspace_id: str | None = None,
) -> list[dict[str, Any]]:
    """Build persisted ``query_metadata['attachments']`` entries for ``chat_upload`` items."""
    upload_items = extract_chat_upload_contexts(additional_context)
    if not upload_items:
        return []

    canonical_ws: str | None = None
    if workspace_id is not None and user_id is not None:
        try:
            canonical_ws = _canonical_workspace_id(user_id, workspace_id)
        except HTTPException:
            canonical_ws = workspace_id
    else:
        canonical_ws = workspace_id

    valid_ids: list[str] = []
    for item in upload_items:
        try:
            valid_ids.append(_validate_uuid(item["upload_id"]))
        except HTTPException:
            continue
    rows_by_id = await db.get_uploads_by_ids(valid_ids) if valid_ids else {}

    out: list[dict[str, Any]] = []
    for item in upload_items:
        raw_id = item["upload_id"]
        row = rows_by_id.get(raw_id.lower())
        if (
            row is not None
            and (user_id is None or str(row["user_id"]) == str(user_id))
            and (
                canonical_ws is None
                or str(row["workspace_id"]) == str(canonical_ws)
            )
        ):
            out.append(_row_to_history_attachment(row))
        else:
            # Never persist unverified or foreign upload_id into conversation history
            # metadata; cross-user / cross-workspace uploads are rejected.
            if user_id is not None or row is not None:
                continue
            mime_hint = str(item.get("mime_type") or "").strip()
            src_kind = str(item.get("source_kind") or "").strip()
            att_type = (
                src_kind
                if src_kind in ("image", "pdf")
                else "pdf"
                if mime_hint == "application/pdf"
                else "image"
                if mime_hint.startswith("image/")
                else "file"
            )
            entry: dict[str, Any] = {
                "name": str(item.get("name") or "file")[:200],
                "type": att_type,
                "size": int(item.get("size") or 0),
                "status": "uploaded",
            }
            if mime_hint:
                entry["mime_type"] = mime_hint
            out.append(entry)
    return out


async def build_ordered_turn_attachment_metadata(
    additional_context: Sequence[Any] | None,
    *,
    inline_metadata: Sequence[dict[str, Any]] | None = None,
    user_id: str | None = None,
    workspace_id: str | None = None,
) -> list[dict[str, Any]]:
    """Combine inline and ``chat_upload`` metadata in exact ``additional_context`` order."""
    if not additional_context:
        return list(inline_metadata or [])
    upload_meta = await build_chat_upload_history_metadata(
        additional_context,
        user_id=user_id,
        workspace_id=workspace_id,
    )
    inline_iter = iter(inline_metadata or ())
    upload_iter = iter(upload_meta)
    combined: list[dict[str, Any]] = []
    for item in additional_context:
        item_type = (
            item.get("type") if isinstance(item, dict) else getattr(item, "type", None)
        )
        if item_type in ("image", "pdf", "file"):
            nxt = next(inline_iter, None)
            if nxt is not None:
                combined.append(nxt)
        elif item_type == "chat_upload":
            nxt = next(upload_iter, None)
            if nxt is not None:
                combined.append(nxt)
    combined.extend(inline_iter)
    combined.extend(upload_iter)
    return combined


async def _free_disk_bytes(sandbox: Any, work_dir: str) -> int | None:
    command, timeout = disk_command(work_dir, breakdown=False)
    try:
        result = await sandbox._runtime_call(
            sandbox.runtime.exec, command, timeout, retry_policy=RetryPolicy.SAFE
        )
    except Exception:
        return None
    reading = parse_df(getattr(result, "stdout", "") or "")
    return reading.free_bytes if reading else None


async def _probe_sandbox_file_matches(
    sandbox: Any,
    abs_target_path: str,
    *,
    expected_size: int,
    expected_sha256: str,
) -> bool:
    """Return True iff ``abs_target_path`` is a regular file with exact ``expected_size`` and SHA-256."""
    clean_sha = str(expected_sha256 or "").strip().lower()
    if not clean_sha or int(expected_size) <= 0:
        return False
    verify_existing_cmd = (
        "python3 -c '"
        "import hashlib, os, sys; "
        "p, exp_sz, exp_sha = sys.argv[1], int(sys.argv[2]), sys.argv[3]; "
        "sys.exit(1) if (not os.path.isfile(p) or os.path.islink(p) or os.path.getsize(p) != exp_sz) else None; "
        "h = hashlib.sha256();\n"
        "with open(p, \"rb\") as f:\n"
        "    while True:\n"
        "        b = f.read(1048576)\n"
        "        if not b: break\n"
        "        h.update(b)\n"
        "sys.exit(0 if h.hexdigest() == exp_sha else 1)"
        "' "
        f"{shlex.quote(abs_target_path)} {int(expected_size)} {shlex.quote(clean_sha)}"
    )
    probe_timeout = max(20, transfer_timeout_s(int(expected_size)))
    try:
        probe = await sandbox._runtime_call(
            sandbox.runtime.exec,
            verify_existing_cmd,
            timeout=probe_timeout,
            total_timeout=max(120.0, float(probe_timeout) + 30.0),
            retry_policy=RetryPolicy.SAFE,
        )
    except Exception:
        return False
    return getattr(probe, "exit_code", 1) == 0


_AFTER_FINAL_RECOVERY_DB_CHECK_HOOK: Any = None


async def _create_restore_grant(
    sandbox: Any, abs_target_path: str, upload_id: str, attempt_id: str
) -> tuple[str, str]:
    """Create a per-attempt target restore grant file under a target-scoped flock before the final DB check."""
    uid_hex = upload_id.replace("-", "")[:12]
    parent_dir = posixpath.dirname(abs_target_path)
    grant_dir = f"{parent_dir}/.wsfiles-grants-{uid_hex}"
    grant_path = f"{grant_dir}/{attempt_id}"
    lock_path = f"{parent_dir}/.wsfiles-tlock-{uid_hex}"
    runtime = getattr(sandbox, "runtime", None)
    if runtime is None or not hasattr(sandbox, "_runtime_call"):
        raise RuntimeError("Sandbox runtime unavailable for restore grant creation")
    script = (
        "import fcntl, os, pathlib, sys\n"
        "parent, lock_p, grant_d, grant_p = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]\n"
        "os.makedirs(parent, exist_ok=True)\n"
        "flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)\n"
        "while True:\n"
        "    fd = os.open(lock_p, flags, 0o600)\n"
        "    try:\n"
        "        fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "        try:\n"
        "            st_fd = os.fstat(fd)\n"
        "            st_path = os.lstat(lock_p)\n"
        "        except FileNotFoundError:\n"
        "            continue\n"
        "        if (st_fd.st_dev, st_fd.st_ino) != (st_path.st_dev, st_path.st_ino):\n"
        "            continue\n"
        "        os.makedirs(grant_d, exist_ok=True)\n"
        "        pathlib.Path(grant_p).write_bytes(b'1')\n"
        "        break\n"
        "    finally:\n"
        "        try: os.close(fd)\n"
        "        except OSError: pass\n"
    )
    res = await sandbox._runtime_call(
        runtime.exec,
        f"python3 -c {shlex.quote(script)} {shlex.quote(parent_dir)} "
        f"{shlex.quote(lock_path)} {shlex.quote(grant_dir)} {shlex.quote(grant_path)}",
        timeout=15,
        retry_policy=RetryPolicy.SAFE,
    )
    if getattr(res, "exit_code", 1) != 0:
        detail = getattr(res, "stderr", None) or getattr(res, "stdout", None) or getattr(res, "exit_code", 1)
        raise RuntimeError(f"Failed to create restore grant for {abs_target_path}: {detail}")
    return grant_path, lock_path


async def _cleanup_restore_grant(
    sandbox: Any, grant_path: str, lock_path: str = ""
) -> None:
    """Remove only this attempt's disposable restore grant without unlinking the shared target lock."""
    del lock_path
    if not grant_path:
        return
    runtime = getattr(sandbox, "runtime", None)
    if runtime is None or not hasattr(sandbox, "_runtime_call"):
        raise RuntimeError("Sandbox runtime unavailable for restore grant cleanup")
    script = (
        "import os, sys\n"
        "grant_p = sys.argv[1]\n"
        "try:\n"
        "    os.unlink(grant_p)\n"
        "except FileNotFoundError:\n"
        "    pass\n"
        "grant_d = os.path.dirname(grant_p)\n"
        "if os.path.basename(grant_d).startswith('.wsfiles-grants-'):\n"
        "    try:\n"
        "        os.rmdir(grant_d)\n"
        "    except OSError:\n"
        "        pass\n"
    )
    res = await sandbox._runtime_call(
        runtime.exec,
        f"python3 -c {shlex.quote(script)} {shlex.quote(grant_path)}",
        timeout=15,
        retry_policy=RetryPolicy.SAFE,
    )
    if getattr(res, "exit_code", 1) != 0:
        detail = getattr(res, "stderr", None) or getattr(res, "stdout", None) or getattr(res, "exit_code", 1)
        raise RuntimeError(f"Failed to clean up restore grant {grant_path}: {detail}")


async def _revoke_restore_grants_in_sandbox(
    sandbox: Any,
    layout: WorkspaceLayout,
    rows: Sequence[Mapping[str, Any]],
    *,
    unlink_target: bool = False,
    pause_in_lock_expr: str = "",
) -> None:
    """Under per-target flock, revoke in-flight restore grants (and optionally unlink target)."""
    if not rows or sandbox is None:
        return
    targets: list[tuple[str, str, str, str, str]] = []
    for row in rows:
        uid = str(row.get("upload_id") or "")
        if not uid:
            continue
        uid_hex = uid.replace("-", "")[:12]
        rel_path = build_sandbox_upload_rel_path(row)
        abs_path = posixpath.join(layout.workspace, rel_path)
        parent_dir = posixpath.dirname(abs_path)
        lock_path = f"{parent_dir}/.wsfiles-tlock-{uid_hex}"
        grant_dir = f"{parent_dir}/.wsfiles-grants-{uid_hex}"
        grant_prefix = f".wsfiles-grant-{uid_hex}-"
        targets.append((parent_dir, lock_path, grant_dir, grant_prefix, abs_path))
    if not targets:
        return
    runtime = getattr(sandbox, "runtime", None)
    if runtime is None or not hasattr(sandbox, "_runtime_call"):
        raise RuntimeError("Sandbox runtime unavailable for restore grant revocation")
    hook_block = f"        {pause_in_lock_expr}\n" if pause_in_lock_expr else ""
    script = (
        "import fcntl, json, os, sys, time\n"
        "items, unlink_tgt = json.loads(sys.argv[1]), sys.argv[2] == '1'\n"
        "flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)\n"
        "for parent, lock_p, grant_d, g_pref, abs_p in items:\n"
        "    if not os.path.isdir(parent):\n"
        "        continue\n"
        "    while True:\n"
        "        fd = os.open(lock_p, flags, 0o600)\n"
        "        try:\n"
        "            fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "            try:\n"
        "                st_fd = os.fstat(fd)\n"
        "                st_path = os.lstat(lock_p)\n"
        "            except FileNotFoundError:\n"
        "                os.close(fd)\n"
        "                continue\n"
        "            if (st_fd.st_dev, st_fd.st_ino) != (st_path.st_dev, st_path.st_ino):\n"
        "                os.close(fd)\n"
        "                continue\n"
        "            break\n"
        "        except BaseException:\n"
        "            try: os.close(fd)\n"
        "            except OSError: pass\n"
        "            raise\n"
        "    try:\n"
        "        pause_env = os.environ.get('WSFILES_TEST_PAUSE_IN_REVOKE_LOCK')\n"
        "        if pause_env:\n"
        "            r_f, g_f = pause_env.split(':', 1)\n"
        "            with open(r_f, 'w', encoding='utf-8') as rf:\n"
        "                rf.write(f'{os.getpid()}:{os.fstat(fd).st_ino}')\n"
        "            dl = time.monotonic() + 15.0\n"
        "            while not os.path.exists(g_f) and time.monotonic() < dl:\n"
        "                time.sleep(0.01)\n"
        f"{hook_block}"
        "        if os.path.lexists(grant_d):\n"
        "            for g_name in list(os.listdir(grant_d)):\n"
        "                try:\n"
        "                    os.unlink(os.path.join(grant_d, g_name))\n"
        "                except FileNotFoundError:\n"
        "                    pass\n"
        "            try:\n"
        "                os.rmdir(grant_d)\n"
        "            except OSError:\n"
        "                pass\n"
        "        for name in list(os.listdir(parent)):\n"
        "            if name.startswith(g_pref):\n"
        "                try:\n"
        "                    os.unlink(os.path.join(parent, name))\n"
        "                except FileNotFoundError:\n"
        "                    pass\n"
        "        if unlink_tgt:\n"
        "            try:\n"
        "                os.unlink(abs_p)\n"
        "            except FileNotFoundError:\n"
        "                pass\n"
        "    finally:\n"
        "        os.close(fd)\n"
    )
    res = await sandbox._runtime_call(
        runtime.exec,
        f"python3 -c {shlex.quote(script)} {shlex.quote(json.dumps(targets))} "
        f"{'1' if unlink_target else '0'}",
        timeout=20,
        retry_policy=RetryPolicy.SAFE,
    )
    if getattr(res, "exit_code", 1) != 0:
        detail = getattr(res, "stderr", None) or getattr(res, "stdout", None) or getattr(res, "exit_code", 1)
        raise RuntimeError(f"Failed to revoke restore grants in sandbox: {detail}")


def _build_stream_finalize_script(
    stage_path: str,
    abs_target_path: str = "",
    expected_size: int = 0,
    expected_sha256: str = "",
    *,
    abs_path: str = "",
    part_path: str = "",
    pause_hook_expr: str = "",
    lock_open_hook_expr: str = "",
    grant_path: str = "",
    lock_path: str = "",
) -> str:
    """Build descriptor-pinned verification and publication script for a streamed stage file."""
    del part_path
    target_path = abs_target_path or abs_path
    open_hook_block = f"            {lock_open_hook_expr}\n" if lock_open_hook_expr else ""
    hook_block = f"    {pause_hook_expr}\n" if pause_hook_expr else ""
    body = (
        "import fcntl, hashlib, os, stat, sys, time\n"
        "stage, target, exp_sz, exp_sha = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]\n"
        "grant_p = sys.argv[5] if len(sys.argv) > 5 else ''\n"
        "lock_p = sys.argv[6] if len(sys.argv) > 6 else ''\n"
        "flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)\n"
        "try:\n"
        "    fd = os.open(stage, flags)\n"
        "except OSError:\n"
        "    sys.exit(2)\n"
        "tlock_fd = None\n"
        "try:\n"
        "    st0 = os.fstat(fd)\n"
        "    if not stat.S_ISREG(st0.st_mode) or st0.st_size != exp_sz:\n"
        "        try: os.unlink(stage)\n"
        "        except OSError: pass\n"
        "        sys.exit(2)\n"
        "    h = hashlib.sha256(); n = 0\n"
        "    while True:\n"
        "        b = os.read(fd, 1048576)\n"
        "        if not b: break\n"
        "        n += len(b); h.update(b)\n"
        "    if n != exp_sz or h.hexdigest() != exp_sha:\n"
        "        try: os.unlink(stage)\n"
        "        except OSError: pass\n"
        "        sys.exit(2)\n"
        "    if lock_p:\n"
        "        os.makedirs(os.path.dirname(lock_p), exist_ok=True)\n"
        "        lflags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)\n"
        "        paused_open = False\n"
        "        while True:\n"
        "            tlock_fd = os.open(lock_p, lflags, 0o600)\n"
        "            if not paused_open:\n"
        "                paused_open = True\n"
        "                open_env = os.environ.get('WSFILES_TEST_PAUSE_AFTER_LOCK_OPEN')\n"
        "                if open_env:\n"
        "                    r_f, g_f = open_env.split(':', 1)\n"
        "                    with open(r_f, 'w', encoding='utf-8') as rf:\n"
        "                        rf.write(f'{os.getpid()}:{os.fstat(tlock_fd).st_ino}')\n"
        "                    dl = time.monotonic() + 15.0\n"
        "                    while not os.path.exists(g_f) and time.monotonic() < dl:\n"
        "                        time.sleep(0.01)\n"
        f"{open_hook_block}"
        "            fcntl.flock(tlock_fd, fcntl.LOCK_EX)\n"
        "            try:\n"
        "                st_tfd = os.fstat(tlock_fd)\n"
        "                st_tlp = os.lstat(lock_p)\n"
        "            except FileNotFoundError:\n"
        "                os.close(tlock_fd)\n"
        "                tlock_fd = None\n"
        "                continue\n"
        "            if (st_tfd.st_dev, st_tfd.st_ino) != (st_tlp.st_dev, st_tlp.st_ino):\n"
        "                os.close(tlock_fd)\n"
        "                tlock_fd = None\n"
        "                continue\n"
        "            break\n"
        "    if grant_p:\n"
        "        if not os.path.exists(grant_p):\n"
        "            try: os.unlink(stage)\n"
        "            except OSError: pass\n"
        "            sys.exit(5)\n"
        "        try: os.unlink(grant_p)\n"
        "        except OSError: pass\n"
        "        grant_d = os.path.dirname(grant_p)\n"
        "        if os.path.basename(grant_d).startswith('.wsfiles-grants-'):\n"
        "            try: os.rmdir(grant_d)\n"
        "            except OSError: pass\n"
        "    grant_env = os.environ.get('WSFILES_TEST_PAUSE_AFTER_GRANT_CHECK')\n"
        "    if grant_env:\n"
        "        r_f, g_f = grant_env.split(':', 1)\n"
        "        with open(r_f, 'w', encoding='utf-8') as rf:\n"
        "            rf.write(f'{os.getpid()}:{target}')\n"
        "        dl = time.monotonic() + 15.0\n"
        "        while not os.path.exists(g_f) and time.monotonic() < dl:\n"
        "            time.sleep(0.01)\n"
        f"{hook_block}"
        "    st1 = os.fstat(fd)\n"
        "    try:\n"
        "        st_link = os.lstat(stage)\n"
        "    except OSError:\n"
        "        sys.stderr.write('Staging descriptor identity changed before publication\\n')\n"
        "        sys.exit(3)\n"
        "    if (\n"
        "        not stat.S_ISREG(st_link.st_mode)\n"
        "        or (st_link.st_dev, st_link.st_ino) != (st0.st_dev, st0.st_ino)\n"
        "        or (st1.st_dev, st1.st_ino) != (st0.st_dev, st0.st_ino)\n"
        "        or st_link.st_size != exp_sz\n"
        "        or st1.st_size != exp_sz\n"
        "    ):\n"
        "        sys.stderr.write('Staging descriptor identity changed before publication\\n')\n"
        "        sys.exit(3)\n"
        "    try:\n"
        "        os.fchmod(fd, 0o644)\n"
        "    except (AttributeError, OSError):\n"
        "        os.chmod(stage, 0o644)\n"
        "    os.replace(stage, target)\n"
        "    st_out = os.lstat(target)\n"
        "    if not stat.S_ISREG(st_out.st_mode) or st_out.st_size != exp_sz:\n"
        "        sys.exit(4)\n"
        "finally:\n"
        "    if tlock_fd is not None:\n"
        "        try: os.close(tlock_fd)\n"
        "        except OSError: pass\n"
        "    os.close(fd)\n"
    )
    return (
        f"python3 -c {shlex.quote(body)} "
        f"{shlex.quote(stage_path)} {shlex.quote(target_path)} "
        f"{int(expected_size)} {shlex.quote(expected_sha256)} "
        f"{shlex.quote(grant_path)} {shlex.quote(lock_path)}"
    )


async def _materialize_via_chunked_stream(
    sandbox: Any,
    *,
    object_key: str,
    abs_target_path: str = "",
    abs_path: str = "",
    expected_size: int,
    expected_sha256: str,
    upload_id: str = "",
    verify_retained_workspace_id: str | None = None,
    pause_hook_expr: str = "",
    lock_open_hook_expr: str = "",
    grant_path: str = "",
    lock_path: str = "",
) -> bool:
    """Fallback streaming writer (4 MiB chunks) when ``pull_direct`` cannot reach MinIO."""
    abs_target_path = abs_target_path or abs_path
    upload_id = upload_id or uuid.uuid4().hex
    uid_hex = upload_id.replace("-", "")[:12]
    attempt_id = uuid.uuid4().hex[:16]
    parent_dir = posixpath.dirname(abs_target_path)
    stage_path = f"{parent_dir}/.wsfiles-stage-{uid_hex}-{attempt_id}"
    part_path = f"{parent_dir}/.wsfiles-part-{uid_hex}-{attempt_id}"
    if verify_retained_workspace_id and not lock_path:
        lock_path = f"{parent_dir}/.wsfiles-tlock-{uid_hex}"

    if verify_retained_workspace_id and not await db.is_upload_retained_for_recovery(
        upload_id, verify_retained_workspace_id
    ):
        return False

    # Fast-path idempotency check if target already holds the exact bytes.
    if await _probe_sandbox_file_matches(
        sandbox,
        abs_target_path,
        expected_size=expected_size,
        expected_sha256=expected_sha256,
    ):
        if verify_retained_workspace_id and not await db.is_upload_retained_for_recovery(
            upload_id, verify_retained_workspace_id
        ):
            return False
        return True

    prep = await sandbox._runtime_call(
        sandbox.runtime.exec,
        f"mkdir -p -- {shlex.quote(parent_dir)} && rm -f -- {shlex.quote(stage_path)} {shlex.quote(part_path)}",
        timeout=20,
        retry_policy=RetryPolicy.SAFE,
    )
    if getattr(prep, "exit_code", 1) != 0:
        raise RuntimeError("Failed to prepare upload directory in sandbox")

    if verify_retained_workspace_id and not grant_path:
        grant_path, lock_path = await _create_restore_grant(
            sandbox, abs_target_path, upload_id, attempt_id
        )
        if not await db.is_upload_retained_for_recovery(
            upload_id, verify_retained_workspace_id
        ):
            await _cleanup_restore_grant(sandbox, grant_path, lock_path)
            return False

    def _open_iterator():
        return storage.iter_stored_object_chunks(
            object_key, chunk_size=_FALLBACK_CHUNK_BYTES
        )

    it = await asyncio.to_thread(_open_iterator)
    try:
        while True:
            chunk = await asyncio.to_thread(next, it, None)
            if chunk is None:
                break
            await sandbox._runtime_call(
                sandbox.runtime.upload_file,
                chunk,
                part_path,
                retry_policy=RetryPolicy.SAFE,
            )
            append_res = await sandbox._runtime_call(
                sandbox.runtime.exec,
                f"cat -- {shlex.quote(part_path)} >> {shlex.quote(stage_path)} && rm -f -- {shlex.quote(part_path)}",
                timeout=30,
                retry_policy=RetryPolicy.SAFE,
            )
            if getattr(append_res, "exit_code", 1) != 0:
                raise RuntimeError("Failed to append streamed chunk in sandbox")

        if verify_retained_workspace_id:
            if not await db.is_upload_retained_for_recovery(
                upload_id, verify_retained_workspace_id
            ):
                await _cleanup_restore_grant(sandbox, grant_path, lock_path)
                await sandbox._runtime_call(
                    sandbox.runtime.exec,
                    f"rm -f -- {shlex.quote(stage_path)} {shlex.quote(part_path)}",
                    timeout=15,
                    retry_policy=RetryPolicy.SAFE,
                )
                return False
            hook = _AFTER_FINAL_RECOVERY_DB_CHECK_HOOK
            if callable(hook):
                await hook(upload_id, abs_target_path)

        finalize_script = _build_stream_finalize_script(
            stage_path,
            abs_target_path,
            expected_size,
            expected_sha256,
            pause_hook_expr=pause_hook_expr,
            lock_open_hook_expr=lock_open_hook_expr,
            grant_path=grant_path,
            lock_path=lock_path,
        )
        fin_timeout = max(30, transfer_timeout_s(expected_size))
        fin_res = await sandbox._runtime_call(
            sandbox.runtime.exec,
            finalize_script,
            timeout=fin_timeout,
            total_timeout=max(120.0, float(fin_timeout) + 30.0),
            retry_policy=RetryPolicy.SAFE,
        )
        exit_code = getattr(fin_res, "exit_code", 1)
        if exit_code == 5:
            await _cleanup_restore_grant(sandbox, grant_path, lock_path)
            return False
        if exit_code != 0:
            raise RuntimeError("Streamed sandbox upload verification failed")
        await _cleanup_restore_grant(sandbox, grant_path, lock_path)
        return True
    except Exception:
        try:
            await _cleanup_restore_grant(sandbox, grant_path, lock_path)
            await sandbox._runtime_call(
                sandbox.runtime.exec,
                f"rm -f -- {shlex.quote(stage_path)} {shlex.quote(part_path)}",
                timeout=15,
                retry_policy=RetryPolicy.SAFE,
            )
        except Exception:
            pass
        raise
    finally:
        try:
            await asyncio.to_thread(it.close)
        except Exception:
            pass


async def _place_row_in_sandbox(
    sandbox: Any,
    row: dict[str, Any],
    *,
    layout: WorkspaceLayout,
    abs_path: str,
    rel_path: str,
    can_direct: bool,
    verify_retained: bool = False,
) -> bool:
    """Place one verified ``dalton_chat_file_uploads`` row at ``abs_path``."""
    size_bytes = int(row["size_bytes"])
    sha256_hex = str(row["actual_sha256"] or "")
    object_key = str(row["object_key"])
    uid = str(row["upload_id"])
    row_ws_id = str(row["workspace_id"])

    if verify_retained and not await db.is_upload_retained_for_recovery(
        uid, row_ws_id
    ):
        return False

    placed = False
    if can_direct and sha256_hex:
        ttl_s = transfer_timeout_s(size_bytes) + 300
        signed_url: str | None = None
        request_headers: dict[str, str] | None = None
        if is_core_profile():
            # Standalone Core: sandboxes live on isolated `sandbox-net` with no
            # direct MinIO access; pull through the backend's short-lived HMAC
            # streaming relay (token sent via header, never in URL path) and
            # verify SHA-256 on both sides.
            relay_req = build_sandbox_object_relay_request(
                sandbox=sandbox,
                upload_id=uid,
                workspace_id=row_ws_id,
                object_key=object_key,
                size_bytes=size_bytes,
                sha256_hex=sha256_hex,
                expires_in=ttl_s,
            )
            if relay_req is not None:
                signed_url, request_headers = relay_req
        else:
            signed_url = await asyncio.to_thread(
                storage.sign_download_url,
                object_key,
                expires_in=ttl_s,
            )
        if signed_url:
            grant_path = ""
            lock_path = ""
            attempt_id = uuid.uuid4().hex[:16]
            if verify_retained:
                grant_path, lock_path = await _create_restore_grant(
                    sandbox, abs_path, uid, attempt_id
                )
                if not await db.is_upload_retained_for_recovery(uid, row_ws_id):
                    await _cleanup_restore_grant(sandbox, grant_path, lock_path)
                    return False
                hook = _AFTER_FINAL_RECOVERY_DB_CHECK_HOOK
                if callable(hook):
                    await hook(uid, abs_path)

            item_spec: dict[str, Any] = {
                "kind": "file",
                "path": rel_path,
                "size": size_bytes,
                "mode": 0o644,
                "sha256": sha256_hex,
                "url": signed_url,
            }
            if request_headers:
                item_spec["headers"] = request_headers
            if grant_path:
                item_spec["grant_file"] = grant_path
                item_spec["lock_file"] = lock_path
            try:
                results = await pull_direct(
                    sandbox,
                    [item_spec],
                    layout=layout,
                    sweep_orphans=False,
                )
            except Exception:
                await _cleanup_restore_grant(sandbox, grant_path, lock_path)
                raise
            res = results.get(rel_path) or {}
            status_val = res.get("status")
            if status_val == "ok":
                await _cleanup_restore_grant(sandbox, grant_path, lock_path)
                placed = True
            elif status_val == "superseded":
                await _cleanup_restore_grant(sandbox, grant_path, lock_path)
                return False
            elif status_val != "unreachable":
                await _cleanup_restore_grant(sandbox, grant_path, lock_path)
                raise RuntimeError(
                    f"Failed to materialize chat attachment {row['filename']}: "
                    f"{res.get('error') or status_val}"
                )
            else:
                await _cleanup_restore_grant(sandbox, grant_path, lock_path)

    if not placed:
        streamed = await _materialize_via_chunked_stream(
            sandbox,
            object_key=object_key,
            abs_target_path=abs_path,
            expected_size=size_bytes,
            expected_sha256=sha256_hex,
            upload_id=uid,
            verify_retained_workspace_id=row_ws_id if verify_retained else None,
        )
        if not streamed:
            return False

    return True


def _sandbox_layout(sandbox: Any, project: ProjectContext | None) -> WorkspaceLayout:
    workspace_fn = getattr(sandbox, "workspace", None)
    if callable(workspace_fn):
        return workspace_fn(project)
    computer_root = str(
        getattr(getattr(sandbox, "config", None), "filesystem", None)
        and sandbox.config.filesystem.working_directory
        or "/home/workspace"
    )
    dir_name = (project.dir_name or "") if project is not None else ""
    return WorkspaceLayout(root=computer_root, dir_name=dir_name)


async def materialize_chat_uploads(
    additional_context: Sequence[Any] | None,
    *,
    sandbox: Any | None,
    user_id: str | None,
    workspace_id: str | None,
    project: ProjectContext | None = None,
    is_existing_colleague_thread: bool = False,
) -> list[str]:
    """Re-verify permissions and materialize ``chat_upload`` attachments into ``work/uploads/``.

    Returns per-file note strings ready for ``build_file_reminder(notes)``.
    Never places raw file bytes into model messages.
    """
    upload_items = extract_chat_upload_contexts(additional_context)
    if not upload_items:
        return []

    if not user_id or not workspace_id:
        raise PermissionError("Missing caller or workspace identity for chat upload")

    _, _, verified_rows = await _validate_attachment_batch(
        upload_items,
        user_id=user_id,
        workspace_id=workspace_id,
        is_existing_colleague_thread=is_existing_colleague_thread,
    )

    for row in verified_rows:
        if not await db.is_upload_retained_for_recovery(
            str(row["upload_id"]), str(row["workspace_id"])
        ):
            raise HTTPException(
                status_code=410,
                detail="Attachment has expired or was removed",
            )

    eff_project = project if project is not None else current_project()
    notes: list[str] = []

    if sandbox is None:
        for row in verified_rows:
            notes.append(
                f"The user attached a file ({row['filename']}, {row['mime_type']}, "
                f"{_format_human_bytes(int(row['size_bytes']))}), but the workspace "
                "sandbox was unavailable so it could not be placed on disk."
            )
        return notes

    layout = _sandbox_layout(sandbox, eff_project)
    can_direct = bool(
        getattr(getattr(sandbox, "provider", None), "direct_blob_transfer", True)
    )

    ordered_targets: list[tuple[dict[str, Any], str, str, int]] = []
    unique_by_abs: dict[str, tuple[dict[str, Any], str, str, int]] = {}
    for row in verified_rows:
        rel_path = build_sandbox_upload_rel_path(row)
        if not sandbox.validate_path(rel_path, eff_project):
            raise PermissionError(f"Invalid sandbox upload target: {rel_path!r}")
        abs_path = sandbox.normalize_path(rel_path, project=eff_project)
        size_bytes = int(row["size_bytes"])
        entry = (row, rel_path, abs_path, size_bytes)
        ordered_targets.append(entry)
        unique_by_abs.setdefault(abs_path, entry)

    async with AsyncExitStack() as lock_stack:
        for abs_path in sorted(unique_by_abs):
            await lock_stack.enter_async_context(sandbox.path_write_lock(abs_path))

        # Re-verify workspace write access right before probing/placing on disk.
        await resolve_and_verify_upload_workspace(
            user_id,
            workspace_id,
            is_existing_colleague_thread=is_existing_colleague_thread,
        )

        missing_or_mismatched: list[tuple[dict[str, Any], str, str, int]] = []
        for abs_path in sorted(unique_by_abs):
            t_row, t_rel, t_abs, t_size = unique_by_abs[abs_path]
            t_uid = str(t_row["upload_id"])
            t_ws = str(t_row["workspace_id"])
            if not await db.is_upload_retained_for_recovery(t_uid, t_ws):
                raise HTTPException(
                    status_code=410,
                    detail="Attachment has expired or was removed",
                )
            exp_sha = str(
                t_row.get("actual_sha256") or t_row.get("expected_sha256") or ""
            )
            if not await _probe_sandbox_file_matches(
                sandbox,
                t_abs,
                expected_size=t_size,
                expected_sha256=exp_sha,
            ):
                missing_or_mismatched.append((t_row, t_rel, t_abs, t_size))
            elif not await db.is_upload_retained_for_recovery(t_uid, t_ws):
                raise HTTPException(
                    status_code=410,
                    detail="Attachment has expired or was removed",
                )

        if missing_or_mismatched:
            total_needed = sum(t_size for _, _, _, t_size in missing_or_mismatched)
            free_bytes = await _free_disk_bytes(sandbox, layout.workspace)
            if (
                free_bytes is not None
                and free_bytes - CRITICAL_FREE_BYTES < total_needed
            ):
                raise RuntimeError(
                    f"Not enough free disk space in workspace ({max(free_bytes, 0) // _MIB} MB free)"
                )

            for t_row, t_rel, t_abs, _ in missing_or_mismatched:
                await resolve_and_verify_upload_workspace(
                    user_id,
                    workspace_id,
                    is_existing_colleague_thread=is_existing_colleague_thread,
                )
                try:
                    placed_ok = await _place_row_in_sandbox(
                        sandbox,
                        t_row,
                        layout=layout,
                        abs_path=t_abs,
                        rel_path=t_rel,
                        can_direct=can_direct,
                        verify_retained=True,
                    )
                except HTTPException:
                    raise
                except Exception as exc:
                    try:
                        still_retained = await db.is_upload_retained_for_recovery(
                            str(t_row["upload_id"]), str(t_row["workspace_id"])
                        )
                    except Exception:
                        still_retained = True
                    if not still_retained:
                        raise HTTPException(
                            status_code=410,
                            detail="Attachment has expired or was removed",
                        ) from exc
                    raise
                if not placed_ok:
                    raise HTTPException(
                        status_code=410,
                        detail="Attachment has expired or was removed",
                    )

        for abs_path in sorted(unique_by_abs):
            t_row, _, _, _ = unique_by_abs[abs_path]
            if not await db.is_upload_retained_for_recovery(
                str(t_row["upload_id"]), str(t_row["workspace_id"])
            ):
                raise HTTPException(
                    status_code=410,
                    detail="Attachment has expired or was removed",
                )

        for row, rel_path, _, size_bytes in ordered_targets:
            mime = str(row.get("mime_type") or "")
            hint = (
                "Read it directly or use Python to inspect it."
                if mime == "application/pdf" or mime.startswith("image/")
                else "Use Python to process it."
            )
            notes.append(
                f"The user attached a file ({row['filename']}, {mime}, "
                f"{_format_human_bytes(size_bytes)}). It has been saved to {rel_path}. "
                f"{hint}"
            )

    return notes


async def verify_steered_chat_uploads(
    payload: dict[str, Any],
) -> tuple[str, str, bool, list[dict[str, Any]]]:
    """Verify workspace write access and attachment state for a steered payload.

    Returns ``(normalized_workspace_id, workspace_owner_id, is_colleague, verified_rows)``.
    Raises :class:`SteerAttachmentPermanentError` on permanent failures and
    :class:`SteerAttachmentTransientError` on transient infrastructure errors.
    """
    chat_uploads = payload.get("chat_uploads")
    if not chat_uploads:
        return "", "", False, []
    user_id = str(payload.get("user_id") or "").strip()
    workspace_id = str(payload.get("workspace_id") or "").strip()
    if not user_id or not workspace_id:
        raise SteerAttachmentPermanentError(
            "invalid_steer_payload",
            "Steered attachment is missing user or workspace identity",
        )

    from src.dalton.sharing import ColleagueAccessRevokedError
    from src.server.database.workspace import get_workspace

    try:
        normalized_ws = _validate_uuid(workspace_id, field_name="workspace_id")
    except HTTPException as exc:
        raise SteerAttachmentPermanentError(
            "invalid_workspace",
            str(exc.detail),
        ) from exc

    try:
        ws_row = await get_workspace(normalized_ws)
    except Exception as exc:
        raise SteerAttachmentTransientError(str(exc)) from exc
    if ws_row is None and not is_home_id(user_id, normalized_ws):
        raise SteerAttachmentPermanentError(
            "workspace_not_found",
            "Target workspace no longer exists",
        )
    if ws_row is not None and str(ws_row.get("status") or "") == "deleted":
        raise SteerAttachmentPermanentError(
            "workspace_deleted",
            "Target workspace has been deleted",
        )

    ws_owner = (
        str(ws_row["user_id"])
        if ws_row and ws_row.get("user_id")
        else user_id
    )
    is_colleague = ws_owner != user_id

    try:
        _, _, verified_rows = await _validate_attachment_batch(
            chat_uploads,
            user_id=user_id,
            workspace_id=normalized_ws,
            is_existing_colleague_thread=is_colleague,
        )
    except ColleagueAccessRevokedError as exc:
        raise SteerAttachmentPermanentError(exc.code, exc.message) from exc
    except PermissionError as exc:
        raise SteerAttachmentPermanentError("forbidden", str(exc)) from exc
    except HTTPException as exc:
        if exc.status_code in (400, 401, 403, 404, 410, 413):
            detail = exc.detail
            msg = (
                str(detail.get("message") or detail)
                if isinstance(detail, dict)
                else str(detail)
            )
            raise SteerAttachmentPermanentError(
                f"http_{exc.status_code}",
                msg,
            ) from exc
        raise SteerAttachmentTransientError(str(exc.detail)) from exc
    except Exception as exc:
        raise SteerAttachmentTransientError(str(exc)) from exc

    return normalized_ws, ws_owner, is_colleague, verified_rows


async def materialize_steered_chat_uploads(
    payload: dict[str, Any],
    *,
    project: ProjectContext | None = None,
    session: Any | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Materialize ``chat_uploads`` on a held steer job into the verified workspace folder.

    Returns ``(model_file_reminder, verified_attachment_metadata)``.
    Raises :class:`SteerAttachmentPermanentError` on authorization/reference failures
    and :class:`SteerAttachmentTransientError` on temporary sandbox/storage errors.
    """
    chat_uploads = payload.get("chat_uploads")
    if not chat_uploads:
        return "", []
    user_id = str(payload.get("user_id") or "").strip()

    from src.dalton.sharing import ColleagueAccessRevokedError
    from src.server.database.workspace_folders import WorkspaceFolderMoving
    from src.server.ports.workspace_layout import WorkspaceLayoutUnavailable
    from src.server.services.thread_agent import resolve_project_context
    from src.server.services.workspace_manager import WorkspaceManager
    from src.server.utils.multimodal_context import build_file_reminder

    normalized_ws, ws_owner, is_colleague, verified_rows = (
        await verify_steered_chat_uploads(payload)
    )

    if session is None:
        try:
            wm = WorkspaceManager.get_instance()
            session = await wm.get_session_for_workspace(normalized_ws, user_id=ws_owner)
        except Exception as exc:
            raise SteerAttachmentTransientError(str(exc)) from exc

    sandbox = getattr(session, "sandbox", None) if session is not None else None
    if sandbox is None:
        raise SteerAttachmentTransientError(
            "Workspace sandbox is unavailable for steered upload"
        )

    eff_project = project if project is not None else current_project()
    try:
        if (
            eff_project is None
            or str(eff_project.workspace_id or "") != normalized_ws
            or not str(eff_project.dir_name or "").strip()
        ):
            eff_project = await resolve_project_context(session, normalized_ws)
    except (WorkspaceLayoutUnavailable, WorkspaceFolderMoving) as exc:
        raise SteerAttachmentTransientError(str(exc)) from exc
    except Exception as exc:
        raise SteerAttachmentTransientError(str(exc)) from exc

    if (
        eff_project is None
        or str(eff_project.workspace_id or "") != normalized_ws
        or not str(eff_project.dir_name or "").strip()
    ):
        raise SteerAttachmentTransientError(
            f"Verified workspace folder is unavailable for workspace {normalized_ws}"
        )

    try:
        notes = await materialize_chat_uploads(
            chat_uploads,
            sandbox=sandbox,
            user_id=user_id,
            workspace_id=normalized_ws,
            project=eff_project,
            is_existing_colleague_thread=is_colleague,
        )
    except ColleagueAccessRevokedError as exc:
        raise SteerAttachmentPermanentError(exc.code, exc.message) from exc
    except PermissionError as exc:
        raise SteerAttachmentPermanentError("forbidden", str(exc)) from exc
    except HTTPException as exc:
        if exc.status_code in (400, 401, 403, 404, 410, 413):
            raise SteerAttachmentPermanentError(
                f"http_{exc.status_code}",
                str(exc.detail),
            ) from exc
        raise SteerAttachmentTransientError(str(exc.detail)) from exc
    except Exception as exc:
        raise SteerAttachmentTransientError(str(exc)) from exc

    verified_meta = [_row_to_history_attachment(row) for row in verified_rows]
    return (build_file_reminder(notes) if notes else ""), verified_meta


# ---------------------------------------------------------------------------
# Cold-workspace recovery, file/workspace delete hooks & bounded sweeper
# ---------------------------------------------------------------------------


async def _load_workspace_permission_state(
    workspace_id: str,
    *,
    conn: Any = None,
) -> tuple[str | None, str | None, dict[str, Any] | None]:
    """Return ``(owner_user_id, status, workspace_row)`` for ``workspace_id``."""
    try:
        normalized_ws = _validate_uuid(workspace_id, field_name="workspace_id")
    except HTTPException:
        return None, "invalid", None

    ws_dict = await db.get_workspace_permission_row(normalized_ws, conn=conn)
    if not ws_dict:
        return None, None, None
    owner_id = str(ws_dict.get("user_id") or "").strip() or None
    status = str(ws_dict.get("status") or "").strip() or None
    return owner_id, status, ws_dict


async def _is_authorized_row_for_recovery(
    row: dict[str, Any],
    *,
    workspace_id: str,
    ws_owner_id: str | None,
    ws_status: str | None,
    ws_row: dict[str, Any] | None,
    conn: Any = None,
) -> bool:
    """Verify retained-row durability, workspace binding, Home single-owner isolation, and key prefix."""
    del conn
    if ws_status in ("deleted", "invalid"):
        return False
    if str(row.get("workspace_id") or "") != str(workspace_id):
        return False
    if (
        str(row.get("state") or "") != "ready"
        or row.get("used_at") is None
        or row.get("cleaned_at") is not None
    ):
        return False

    object_key = str(row.get("object_key") or "")
    if not storage.is_chat_upload_key_for_workspace(object_key, workspace_id):
        return False

    size_bytes = int(row.get("size_bytes") or 0)
    if size_bytes <= 0 or size_bytes > MAX_CHAT_UPLOAD_BYTES:
        return False

    row_user_id = str(row.get("user_id") or "").strip()
    if not row_user_id:
        return False

    if ws_owner_id is None:
        # Unbound Home before its workspaces row is inserted: must match row_user_id's Home ID.
        return is_home_id(row_user_id, workspace_id)

    # Cross-user upload in Home (or Home stand-in) is never allowed.
    if is_reserved_row(ws_row) or is_home_id(ws_owner_id, workspace_id):
        return row_user_id == ws_owner_id

    # Accepted files in a live non-Home workspace belong to that workspace's retained content
    # even if a former collaborator's sharing permission was later removed.
    return ws_row is not None


async def has_retained_workspace_chat_uploads(
    workspace_id: str,
    *,
    conn: Any = None,
) -> bool:
    """True when ``workspace_id`` has active accepted chat uploads owed on cold restore."""
    if not get_dalton_settings().enabled:
        return False
    if not storage.is_chat_upload_storage_configured():
        return False
    try:
        normalized_ws = _validate_uuid(workspace_id, field_name="workspace_id")
    except HTTPException:
        return False
    return await db.has_retained_workspace_uploads(normalized_ws, conn=conn)


async def _probe_missing_sandbox_paths(
    sandbox: Any, abs_paths: Sequence[str]
) -> set[str]:
    if not abs_paths:
        return set()
    quoted = " ".join(shlex.quote(p) for p in abs_paths)
    probe_cmd = (
        f"for p in {quoted}; do "
        'if [ ! -f "$p" ] || [ -L "$p" ]; then printf \'%s\\n\' "$p"; fi; '
        "done"
    )
    res = await sandbox._runtime_call(
        sandbox.runtime.exec,
        probe_cmd,
        timeout=20,
        retry_policy=RetryPolicy.SAFE,
    )
    if getattr(res, "exit_code", 1) != 0:
        return set(abs_paths)
    stdout = getattr(res, "stdout", "") or ""
    return {line.strip() for line in stdout.splitlines() if line.strip()}


async def rematerialize_workspace_chat_uploads(
    workspace_id: str,
    sandbox: Any | None,
    *,
    layout: WorkspaceLayout | None = None,
    project: ProjectContext | None = None,
    conn: Any = None,
) -> dict[str, int]:
    """Rematerialize missing accepted chat uploads into ``layout`` on cold restore or turn start."""
    if (
        sandbox is None
        or not workspace_id
        or not get_dalton_settings().enabled
        or not storage.is_chat_upload_storage_configured()
    ):
        return {"restored": 0, "errors": 0}

    if layout is None:
        eff_project = project if project is not None else current_project()
        layout = _sandbox_layout(sandbox, eff_project)

    try:
        normalized_ws = _validate_uuid(workspace_id, field_name="workspace_id")
    except HTTPException:
        return {"restored": 0, "errors": 0}

    rows = await db.list_retained_workspace_uploads(normalized_ws, conn=conn)
    if not rows:
        return {"restored": 0, "errors": 0}

    ws_owner_id, ws_status, ws_row = await _load_workspace_permission_state(
        normalized_ws, conn=conn
    )
    if ws_status in ("deleted", "invalid"):
        return {"restored": 0, "errors": 0}

    target_project = ProjectContext(
        workspace_id=normalized_ws,
        dir_name=layout.dir_name,
    )
    authorized: list[tuple[dict[str, Any], str, str]] = []
    for row in rows:
        ok = await _is_authorized_row_for_recovery(
            row,
            workspace_id=normalized_ws,
            ws_owner_id=ws_owner_id,
            ws_status=ws_status,
            ws_row=ws_row,
            conn=conn,
        )
        if not ok:
            logger.warning(
                "Skipping unauthorized chat upload %s during recovery for workspace %s",
                row.get("upload_id"),
                normalized_ws,
            )
            continue
        rel_path = build_sandbox_upload_rel_path(row)
        abs_path = posixpath.join(layout.workspace, rel_path)
        if not sandbox.validate_path(rel_path, target_project):
            logger.warning(
                "Skipping invalid sandbox target %r for chat upload %s",
                abs_path,
                row.get("upload_id"),
            )
            continue
        authorized.append((row, rel_path, abs_path))

    if not authorized:
        return {"restored": 0, "errors": 0}

    missing_abs = await _probe_missing_sandbox_paths(
        sandbox, [abs_p for _, _, abs_p in authorized]
    )
    missing_entries = [
        entry for entry in authorized if entry[2] in missing_abs
    ]
    if not missing_entries:
        return {"restored": 0, "errors": 0}

    total_needed = sum(int(r["size_bytes"]) for r, _, _ in missing_entries)
    free_bytes = await _free_disk_bytes(sandbox, layout.workspace)
    if free_bytes is not None and free_bytes - CRITICAL_FREE_BYTES < total_needed:
        logger.warning(
            "Insufficient free disk space (%s bytes) to restore %d chat upload(s) in workspace %s",
            free_bytes,
            len(missing_entries),
            normalized_ws,
        )
        return {"restored": 0, "errors": len(missing_entries)}

    can_direct = bool(
        getattr(getattr(sandbox, "provider", None), "direct_blob_transfer", True)
    )
    restored = 0
    errors = 0
    for row, rel_path, abs_path in sorted(missing_entries, key=lambda e: e[2]):
        try:
            async with sandbox.path_write_lock(abs_path):
                if not await db.is_upload_retained_for_recovery(
                    str(row["upload_id"]), normalized_ws, conn=conn
                ):
                    continue
                if await _probe_sandbox_file_matches(
                    sandbox,
                    abs_path,
                    expected_size=int(row["size_bytes"]),
                    expected_sha256=str(row.get("actual_sha256") or ""),
                ):
                    continue
                placed_ok = await _place_row_in_sandbox(
                    sandbox,
                    row,
                    layout=layout,
                    abs_path=abs_path,
                    rel_path=rel_path,
                    can_direct=can_direct,
                    verify_retained=True,
                )
                if not placed_ok:
                    continue
            restored += 1
        except Exception as exc:
            try:
                retained = await db.is_upload_retained_for_recovery(
                    str(row["upload_id"]), normalized_ws, conn=conn
                )
            except Exception:
                retained = True
            if not retained:
                continue
            errors += 1
            logger.warning(
                "Failed to rematerialize chat upload %s (%s) in workspace %s: %s",
                row.get("upload_id"),
                rel_path,
                normalized_ws,
                exc,
            )
    return {"restored": restored, "errors": errors}


async def ensure_workspace_chat_uploads_present(
    workspace_id: str | None,
    sandbox: Any | None,
    *,
    project: ProjectContext | None = None,
) -> dict[str, int]:
    """Ensure retained workspace chat uploads exist on disk before a turn runs."""
    if not workspace_id or sandbox is None:
        return {"restored": 0, "errors": 0}
    eff_project = project if project is not None else current_project()
    layout = _sandbox_layout(sandbox, eff_project)
    return await rematerialize_workspace_chat_uploads(
        workspace_id, sandbox, layout=layout
    )


async def list_retained_workspace_file_tree_entries(
    workspace_id: str,
) -> list[dict[str, Any]]:
    """Return offline file-tree metadata entries for retained chat uploads."""
    if not get_dalton_settings().enabled:
        return []
    try:
        normalized_ws = _validate_uuid(workspace_id, field_name="workspace_id")
    except HTTPException:
        return []
    rows = await db.list_retained_workspace_uploads(normalized_ws)
    if not rows:
        return []
    ws_owner_id, ws_status, ws_row = await _load_workspace_permission_state(
        normalized_ws
    )
    if ws_status in ("deleted", "invalid"):
        return []

    out: list[dict[str, Any]] = []
    for row in rows:
        if not await _is_authorized_row_for_recovery(
            row,
            workspace_id=normalized_ws,
            ws_owner_id=ws_owner_id,
            ws_status=ws_status,
            ws_row=ws_row,
        ):
            continue
        rel_path = build_sandbox_upload_rel_path(row)
        out.append(
            {
                "path": rel_path,
                "name": posixpath.basename(rel_path),
                "size": int(row["size_bytes"]),
                "mime_type": row.get("mime_type"),
                "is_binary": True,
                "modified_at": row.get("used_at") or row.get("updated_at"),
            }
        )
    return out


async def _match_retained_uploads_by_client_paths(
    canonical_ws: str,
    client_paths: Sequence[str],
    *,
    include_delete_pending: bool = True,
) -> list[dict[str, Any]]:
    normalized_targets: set[str] = set()
    for raw_p in client_paths:
        cleaned = str(raw_p or "").strip().lstrip("/")
        if not cleaned:
            continue
        try:
            normalized_targets.add(lexical_path(cleaned))
        except Exception:
            continue
    if not normalized_targets:
        return []

    retained = await db.list_retained_workspace_uploads(
        canonical_ws, include_delete_pending=include_delete_pending
    )
    if not retained:
        return []

    matched_rows: list[dict[str, Any]] = []
    for row in retained:
        rel_path = build_sandbox_upload_rel_path(row)
        if rel_path in normalized_targets or any(
            rel_path.startswith(f"{d}/") for d in normalized_targets
        ):
            matched_rows.append(row)
    return matched_rows


async def _match_retained_upload_ids_by_client_paths(
    canonical_ws: str,
    client_paths: Sequence[str],
    *,
    include_delete_pending: bool = True,
) -> list[str]:
    rows = await _match_retained_uploads_by_client_paths(
        canonical_ws, client_paths, include_delete_pending=include_delete_pending
    )
    return [str(r["upload_id"]) for r in rows]


async def begin_delete_workspace_chat_uploads(
    *,
    workspace_id: str,
    caller_user_id: str,
    candidate_client_paths: Sequence[str] = (),
    target_client_paths: Sequence[str] = (),
    sandbox: Any | None = None,
    layout: WorkspaceLayout | None = None,
) -> list[str]:
    """Fence retained chat uploads matching ``candidate_client_paths`` before sandbox ``rm``."""
    paths = candidate_client_paths or target_client_paths
    if not paths or not get_dalton_settings().enabled:
        return []
    canonical_ws = await resolve_and_verify_file_delete_workspace(
        caller_user_id, workspace_id
    )
    matched_rows = await _match_retained_uploads_by_client_paths(
        canonical_ws, paths, include_delete_pending=True
    )
    if not matched_rows:
        return []
    matched_ids = [str(r["upload_id"]) for r in matched_rows]
    fenced = await db.mark_uploads_delete_pending(
        matched_ids, workspace_id=canonical_ws
    )
    if sandbox is not None:
        eff_layout = layout or _sandbox_layout(sandbox, current_project())
        await _revoke_restore_grants_in_sandbox(
            sandbox,
            eff_layout,
            matched_rows,
            unlink_target=False,
        )
    return fenced


async def abort_delete_workspace_chat_uploads(
    *,
    workspace_id: str,
    caller_user_id: str,
    failed_client_paths: Sequence[str] = (),
    aborted_client_paths: Sequence[str] = (),
) -> int:
    """Clear the delete fence for uploads whose sandbox ``rm`` failed."""
    paths = failed_client_paths or aborted_client_paths
    if not paths or not get_dalton_settings().enabled:
        return 0
    canonical_ws = await resolve_and_verify_file_delete_workspace(
        caller_user_id, workspace_id
    )
    matched_ids = await _match_retained_upload_ids_by_client_paths(
        canonical_ws, paths, include_delete_pending=True
    )
    if not matched_ids:
        return 0
    return await db.clear_uploads_delete_pending(
        matched_ids, workspace_id=canonical_ws
    )


async def retire_deleted_workspace_chat_uploads(
    *,
    workspace_id: str,
    caller_user_id: str,
    deleted_client_paths: Sequence[str],
    sandbox: Any | None = None,
    layout: WorkspaceLayout | None = None,
) -> int:
    """Retire and clean retained chat uploads whose ``work/uploads/...`` file was deleted."""
    if not deleted_client_paths or not get_dalton_settings().enabled:
        return 0

    canonical_ws = await resolve_and_verify_file_delete_workspace(
        caller_user_id, workspace_id
    )
    matched_rows = await _match_retained_uploads_by_client_paths(
        canonical_ws, deleted_client_paths, include_delete_pending=True
    )
    if not matched_rows:
        return 0
    matched_ids = [str(r["upload_id"]) for r in matched_rows]

    await db.mark_uploads_delete_pending(
        matched_ids, workspace_id=canonical_ws
    )
    if sandbox is not None:
        eff_layout = layout or _sandbox_layout(sandbox, current_project())
        await _revoke_restore_grants_in_sandbox(
            sandbox,
            eff_layout,
            matched_rows,
            unlink_target=True,
        )

    retired_rows = await db.retire_uploads_by_ids(
        matched_ids, workspace_id=canonical_ws
    )
    cleaned_count = 0
    if storage.is_chat_upload_storage_configured():
        for row in retired_rows:
            if not storage.is_chat_upload_key_for_workspace(
                str(row.get("object_key") or ""), canonical_ws
            ):
                continue
            had_completing = bool(row.get("had_completing"))
            if await _cleanup_storage_objects(
                row, mark_cleaned_on_success=not had_completing
            ):
                cleaned_count += 1
    return cleaned_count


async def cleanup_deleted_workspace_chat_uploads(
    workspace_id: str,
    *,
    caller_user_id: str | None = None,
) -> int:
    """Retire and clean all chat uploads for a tombstoned (``status='deleted'``) workspace."""
    if not get_dalton_settings().enabled:
        return 0
    normalized_ws = _validate_uuid(workspace_id, field_name="workspace_id")
    ws_owner_id, ws_status, _ = await _load_workspace_permission_state(normalized_ws)
    if caller_user_id is not None and str(caller_user_id) != str(ws_owner_id or ""):
        raise HTTPException(status_code=403, detail="Forbidden")
    if ws_status != "deleted":
        raise HTTPException(
            status_code=409,
            detail="Workspace must be deleted before purging workspace chat uploads",
        )

    retired_rows = await db.retire_workspace_uploads(normalized_ws)
    cleaned_count = 0
    if storage.is_chat_upload_storage_configured():
        for row in retired_rows:
            if not storage.is_chat_upload_key_for_workspace(
                str(row.get("object_key") or ""), normalized_ws
            ):
                continue
            had_completing = bool(row.get("had_completing"))
            if await _cleanup_storage_objects(
                row, mark_cleaned_on_success=not had_completing
            ):
                cleaned_count += 1
    return cleaned_count


async def sweep_expired_chat_uploads_once(
    *,
    limit: int = CLEANUP_BATCH_LIMIT,
    now: datetime | None = None,
) -> int:
    """Clean up one bounded batch of expired/aborted/failed ``chat-uploads/`` objects."""
    if not get_dalton_settings().enabled:
        return 0
    if not storage.is_chat_upload_storage_configured():
        return 0

    claimed = await db.claim_cleanup_batch(limit=limit, now=now)
    cleaned_count = 0
    for row in claimed:
        uid = str(row["upload_id"])
        row_claim_token = str(row.get("claim_token") or "")
        try:
            ok = await _cleanup_storage_objects(
                row,
                claim_token=row_claim_token or None,
                mark_cleaned_on_success=True,
            )
            if ok:
                cleaned_count += 1
            elif row_claim_token:
                await db.release_cleanup_claim(uid, claim_token=row_claim_token)
        except Exception as exc:
            logger.warning("Cleanup failed for chat upload %s: %s", uid, exc)
            if row_claim_token:
                await db.release_cleanup_claim(uid, claim_token=row_claim_token)

    await db.prune_cleaned_rows(now=now)
    return cleaned_count


async def run_chat_upload_cleanup_loop(
    *, interval_s: float = CLEANUP_INTERVAL_S
) -> None:
    """Periodic lifespan cleanup loop for ``dalton_chat_file_uploads``."""
    if not is_chat_upload_cleanup_enabled():
        return
    while True:
        await asyncio.sleep(interval_s)
        try:
            await sweep_expired_chat_uploads_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Chat upload cleanup sweep error: %s", exc)
