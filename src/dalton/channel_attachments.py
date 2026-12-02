"""Streaming inbound attachment ingestion for Channel Gateway.

Receives inbound attachment bytes from ``PUT /api/v1/dalton/channels/internal/attachments/upload``
without materializing large files in backend memory:

- Bounded worker concurrency via ``Semaphore(4)`` (at most ``4 * 8 MiB = 32 MiB``
  of in-flight part buffers per backend worker process).
- When main object storage with S3 multipart support is enabled:
  - Enforces the per-channel inbound cap (Feishu 100 MiB, Discord 100 MiB,
    Weixin 20 MiB), further bounded by ``RELAY_MAX_BYTES`` and ``scan_cap_bytes``.
  - ``<= 8 MiB`` uploads directly to ``blobs/{storage_user_id}/{sha256}`` and
    registers ``workspace_file_blobs``.
  - ``> 8 MiB`` streams fixed ``8 MiB`` parts to ``uploads/{storage_user_id}/{upload_id}``
    via ``upload_part`` (clearing each part buffer immediately after upload),
    completes the multipart upload, copies server-side into
    ``blobs/{storage_user_id}/{sha256}`` and registers ``workspace_file_blobs``
    so end-of-turn ``sync_to_db`` skips re-uploading the same digest.
  - Materializes into the live sandbox via ``pull_direct`` when direct pull is
    available, or via bounded ``4 MiB`` range chunks with descriptor-pinned
    SHA-256 verification and atomic rename (preserving Weixin double-lock guards).
- When main object storage is disabled (e.g. Core with ``STORAGE_PROVIDER=none``):
  - Keeps the legacy 20 MiB per-file limit and writes directly to the sandbox
    without touching object storage or ``workspace_file_blobs``.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import logging
import posixpath
import shlex
from typing import Any
import uuid

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from ptc_agent.core.paths import WorkspaceLayout, logged_path
from ptc_agent.core.sandbox.retry import RetryPolicy
from src.dalton.database.weixin_multi_account import (
    has_weixin_upload_headers,
    verify_weixin_upload_headers,
)
from src.dalton.profile import is_core_profile
from src.server.app.workspace_files._shared import (
    RoutePaths,
    _is_non_owner_blocked_path,
    _virtual_file,
)
from src.server.database.blob_keys import (
    BLOB_CONTENT_TYPE,
    RELAY_MAX_BYTES,
    blob_key,
    upload_key,
)
from src.server.database.shared_workspaces import is_holder
from src.server.database.workspace_file_blobs import (
    registered_blobs,
    store_blob,
    store_blob_by_copy,
)
from src.server.models.workspace import served_from_mirror
from src.server.services.artifacts.snapshot import keep_updated_after_change
from src.server.services.persistence.transfer import (
    held_bytes_budget,
    pull_direct,
    sandbox_pulls_from_store,
    scan_cap_bytes,
    transfer_timeout_s,
)
from src.server.services.workspace_files import (
    acquire_sandbox_to_change,
    contained_target,
    not_running_for_upload,
    owner_layout,
    reached_workspace_on_computer,
    record_fs_bytes,
)
from src.utils import storage

logger = logging.getLogger(__name__)

_MIB = 1024 * 1024

PART_BYTES = 8 * _MIB
SANDBOX_CHUNK_BYTES = 4 * _MIB
MAX_CONCURRENT_STREAM_UPLOADS = 4
LEGACY_MAX_ATTACHMENT_BYTES = 20 * _MIB

CHANNEL_INBOUND_MAX_BYTES: dict[str, int] = {
    "feishu": 100 * _MIB,
    "discord": 100 * _MIB,
    "weixin": 20 * _MIB,
}

_stream_semaphores: dict[asyncio.AbstractEventLoop, asyncio.Semaphore] = {}


def _get_stream_upload_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _stream_semaphores.get(loop)
    if sem is None:
        _stream_semaphores.clear()
        sem = _stream_semaphores[loop] = asyncio.Semaphore(
            MAX_CONCURRENT_STREAM_UPLOADS
        )
    return sem


def _format_limit_mb(limit_bytes: int) -> str:
    if limit_bytes % _MIB == 0 and limit_bytes >= _MIB:
        return f"{limit_bytes // _MIB} MB"
    return f"{max(1.0, round(limit_bytes / _MIB, 1))} MB"


def _too_large_error(limit_bytes: int) -> HTTPException:
    return HTTPException(
        status_code=413,
        detail={
            "code": "attachment_too_large",
            "max_bytes": limit_bytes,
            "message": f"Attachment exceeds the {_format_limit_mb(limit_bytes)} per-file limit.",
        },
    )


def resolve_inbound_attachment_cap(
    platform: str,
    *,
    sandbox: Any | None = None,
    blobs_on: bool | None = None,
    multipart_on: bool | None = None,
) -> tuple[int, bool]:
    """Return ``(max_bytes, use_blob_streaming)`` for an inbound channel upload."""
    normalized = str(platform or "").strip().lower()
    if normalized not in CHANNEL_INBOUND_MAX_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported channel platform: {platform!r}",
        )
    channel_limit = CHANNEL_INBOUND_MAX_BYTES[normalized]
    storage_on = storage.is_storage_enabled() if blobs_on is None else bool(blobs_on)
    mp_on = storage.multipart_enabled() if multipart_on is None else bool(multipart_on)
    use_blob_streaming = storage_on and mp_on

    if use_blob_streaming:
        cap = min(channel_limit, RELAY_MAX_BYTES)
        if sandbox is not None:
            scan_cap = scan_cap_bytes(sandbox, blobs_on=True)
            if scan_cap is not None:
                cap = min(cap, scan_cap)
        return cap, True

    cap = min(LEGACY_MAX_ATTACHMENT_BYTES, channel_limit)
    if sandbox is not None:
        scan_cap = scan_cap_bytes(sandbox, blobs_on=storage_on)
        if scan_cap is not None:
            cap = min(cap, scan_cap)
    return cap, False


def _parse_declared_content_length(request: Request) -> int | None:
    raw = request.headers.get("content-length")
    if raw is None or not str(raw).strip():
        return None
    try:
        parsed = int(str(raw).strip())
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail="Invalid Content-Length header"
        ) from exc
    if parsed < 0:
        raise HTTPException(status_code=400, detail="Invalid Content-Length header")
    return parsed


def _weixin_guard_error_response(exc: HTTPException) -> JSONResponse | None:
    if (
        exc.status_code in (400, 409)
        and isinstance(exc.detail, dict)
        and "code" in exc.detail
    ):
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "code": str(exc.detail["code"]),
                "message": str(exc.detail.get("message") or ""),
            },
        )
    return None


async def _check_weixin_upload_guard(
    request: Request,
    user_id: str,
) -> JSONResponse | None:
    try:
        await verify_weixin_upload_headers(request=request, user_id=user_id)
    except HTTPException as exc:
        resp = _weixin_guard_error_response(exc)
        if resp is not None:
            return resp
        raise
    return None


def _cmd_succeeded(res: Any) -> bool:
    if res is False:
        return False
    if isinstance(res, dict):
        if res.get("success") is False:
            return False
        if res.get("exit_code") not in (None, 0):
            return False
        if res.get("returncode") not in (None, 0):
            return False
        return True
    exit_code = getattr(res, "exit_code", None)
    if exit_code is not None:
        return exit_code == 0
    return True


async def _exec_sandbox_command(
    sandbox: Any,
    cmd: str,
    *,
    timeout: int = 30,
) -> Any:
    runtime = getattr(sandbox, "runtime", None)
    runtime_call = getattr(sandbox, "_runtime_call", None)
    if callable(runtime_call) and runtime is not None and hasattr(runtime, "exec"):
        return await runtime_call(
            runtime.exec,
            cmd,
            timeout=timeout,
            retry_policy=RetryPolicy.SAFE,
        )
    return await sandbox.execute_bash_command(cmd)


async def _upload_sandbox_chunk(
    sandbox: Any,
    target_path: str,
    chunk: bytes,
) -> bool:
    runtime = getattr(sandbox, "runtime", None)
    runtime_call = getattr(sandbox, "_runtime_call", None)
    if (
        callable(runtime_call)
        and runtime is not None
        and hasattr(runtime, "upload_file")
    ):
        await runtime_call(
            runtime.upload_file,
            chunk,
            target_path,
            retry_policy=RetryPolicy.SAFE,
        )
        return True
    return bool(await sandbox.aupload_file_bytes(target_path, chunk))


def _build_verify_and_publish_script(
    stage_path: str,
    target_path: str,
    expected_size: int,
    expected_sha256: str,
) -> str:
    body = (
        "import hashlib, os, stat, sys\n"
        "stage, target, exp_sz, exp_sha = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]\n"
        "flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)\n"
        "try:\n"
        "    fd = os.open(stage, flags)\n"
        "except OSError:\n"
        "    sys.exit(2)\n"
        "try:\n"
        "    st0 = os.fstat(fd)\n"
        "    if not stat.S_ISREG(st0.st_mode) or st0.st_size != exp_sz:\n"
        "        sys.exit(2)\n"
        "    h = hashlib.sha256(); n = 0\n"
        "    while True:\n"
        "        b = os.read(fd, 1048576)\n"
        "        if not b: break\n"
        "        n += len(b); h.update(b)\n"
        "    if n != exp_sz or h.hexdigest() != exp_sha:\n"
        "        sys.exit(2)\n"
        "    try:\n"
        "        os.fchmod(fd, 0o644)\n"
        "    except (AttributeError, OSError):\n"
        "        os.chmod(stage, 0o644)\n"
        "    if os.path.isdir(target):\n"
        "        sys.exit(3)\n"
        "    os.replace(stage, target)\n"
        "finally:\n"
        "    os.close(fd)\n"
    )
    return (
        f"python3 -c {shlex.quote(body)} "
        f"{shlex.quote(stage_path)} {shlex.quote(target_path)} "
        f"{int(expected_size)} {shlex.quote(expected_sha256)}"
    )


async def _stream_request_to_blob(
    request: Request,
    *,
    blob_owner_id: str,
    upload_cap: int,
    declared_length: int | None,
) -> tuple[int, str, str, bytes | None]:
    """Stream ``request.stream()`` into main bucket in ``<= 8 MiB`` parts and register blob.

    Returns ``(total_bytes, sha256_hex, blob_object_key, inline_bytes_if_small)``.
    ``inline_bytes_if_small`` is non-None only when ``total_bytes <= SANDBOX_CHUNK_BYTES``
    (4 MiB) so small uploads avoid an extra object-storage read when writing to the sandbox.
    """
    sem = _get_stream_upload_semaphore()
    async with sem:
        sha256_hasher = hashlib.sha256()
        total_bytes = 0
        part_buf = bytearray()
        upload_obj_key: str | None = None
        store_upload_id: str | None = None
        uploaded_parts: list[tuple[int, str]] = []
        part_number = 0
        multipart_completed = False

        async def _flush_part(data: bytes) -> None:
            nonlocal upload_obj_key, store_upload_id, part_number
            if store_upload_id is None:
                uid = str(uuid.uuid4())
                upload_obj_key = upload_key(blob_owner_id, uid)
                store_upload_id = await asyncio.to_thread(
                    storage.open_multipart_upload,
                    upload_obj_key,
                    content_type=BLOB_CONTENT_TYPE,
                )
                if not store_upload_id:
                    raise HTTPException(
                        status_code=503,
                        detail="Object storage multipart upload is unavailable",
                    )
            part_number += 1
            content_md5 = base64.b64encode(hashlib.md5(data).digest()).decode("ascii")
            etag = await asyncio.to_thread(
                storage.upload_part,
                upload_obj_key,
                store_upload_id,
                part_number=part_number,
                data=data,
                content_md5=content_md5,
            )
            if not etag:
                raise HTTPException(
                    status_code=503,
                    detail="Failed to store attachment upload part",
                )
            uploaded_parts.append((part_number, etag))

        try:
            async for raw_chunk in request.stream():
                if not raw_chunk:
                    continue
                view = memoryview(raw_chunk)
                chunk_len = len(view)
                if total_bytes + chunk_len > upload_cap:
                    raise _too_large_error(upload_cap)
                total_bytes += chunk_len
                sha256_hasher.update(view)

                offset = 0
                while offset < chunk_len:
                    if len(part_buf) == PART_BYTES:
                        payload = bytes(part_buf)
                        part_buf.clear()
                        await _flush_part(payload)
                        del payload
                    space = PART_BYTES - len(part_buf)
                    take = min(space, chunk_len - offset)
                    part_buf.extend(view[offset : offset + take])
                    offset += take

            if declared_length is not None and total_bytes != declared_length:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Attachment stream truncated: expected {declared_length} bytes, "
                        f"received {total_bytes}"
                    ),
                )

            sha256_hex = sha256_hasher.hexdigest()
            final_blob_key = blob_key(blob_owner_id, sha256_hex)

            if store_upload_id is None:
                single_payload = bytes(part_buf)
                part_buf.clear()
                already = await registered_blobs(blob_owner_id, [sha256_hex])
                if sha256_hex not in already:
                    await store_blob(blob_owner_id, sha256_hex, single_payload)
                inline_bytes = (
                    single_payload
                    if total_bytes <= SANDBOX_CHUNK_BYTES
                    else None
                )
                return total_bytes, sha256_hex, final_blob_key, inline_bytes

            if part_buf:
                tail = bytes(part_buf)
                part_buf.clear()
                await _flush_part(tail)
                del tail

            completed = await asyncio.to_thread(
                storage.complete_multipart_upload,
                upload_obj_key,
                store_upload_id,
                uploaded_parts,
            )
            if not completed:
                raise HTTPException(
                    status_code=503,
                    detail="Failed to complete multipart attachment upload",
                )
            multipart_completed = True

            already = await registered_blobs(blob_owner_id, [sha256_hex])
            if sha256_hex not in already:
                await store_blob_by_copy(
                    blob_owner_id,
                    sha256_hex,
                    upload_obj_key,
                    total_bytes,
                )

            try:
                await asyncio.to_thread(storage.delete_object, upload_obj_key)
            except Exception as cleanup_exc:
                logger.warning(
                    "Best-effort cleanup of temp upload key %s failed: %s",
                    upload_obj_key,
                    cleanup_exc,
                )
            return total_bytes, sha256_hex, final_blob_key, None
        except Exception:
            part_buf.clear()
            if upload_obj_key is not None:
                try:
                    if multipart_completed:
                        await asyncio.to_thread(storage.delete_object, upload_obj_key)
                    elif store_upload_id is not None:
                        await asyncio.to_thread(
                            storage.abort_multipart_upload,
                            upload_obj_key,
                            store_upload_id,
                        )
                except Exception as abort_exc:
                    logger.warning(
                        "Failed to clean up aborted channel attachment upload %s: %s",
                        upload_obj_key,
                        abort_exc,
                    )
            raise


async def _write_blob_chunks_to_stage(
    sandbox: Any,
    *,
    blob_obj_key: str,
    stage_path: str,
    part_path: str,
    total_bytes: int,
) -> None:
    parent_dir = posixpath.dirname(stage_path)
    prep = await _exec_sandbox_command(
        sandbox,
        f"mkdir -p -- {shlex.quote(parent_dir)} && : > {shlex.quote(stage_path)} && rm -f -- {shlex.quote(part_path)}",
        timeout=20,
    )
    if not _cmd_succeeded(prep):
        raise HTTPException(
            status_code=500, detail="Failed to prepare sandbox upload stage"
        )

    offset = 0
    while offset < total_bytes:
        chunk_len = min(SANDBOX_CHUNK_BYTES, total_bytes - offset)
        chunk = await asyncio.to_thread(
            storage.get_bytes_range,
            blob_obj_key,
            offset,
            chunk_len,
        )
        if chunk is None or len(chunk) != chunk_len:
            raise HTTPException(
                status_code=503,
                detail="Failed to read attachment chunk from object storage",
            )
        ok = await _upload_sandbox_chunk(sandbox, part_path, chunk)
        del chunk
        if not ok:
            raise HTTPException(
                status_code=500, detail="Failed to write attachment chunk to sandbox"
            )
        append_res = await _exec_sandbox_command(
            sandbox,
            f"cat -- {shlex.quote(part_path)} >> {shlex.quote(stage_path)} && rm -f -- {shlex.quote(part_path)}",
            timeout=30,
        )
        if not _cmd_succeeded(append_res):
            raise HTTPException(
                status_code=500, detail="Failed to append attachment chunk in sandbox"
            )
        offset += chunk_len


async def _materialize_blob_to_sandbox(
    sandbox: Any,
    *,
    workspace: dict[str, Any],
    normalized_path: str,
    rel_path: str,
    blob_obj_key: str,
    total_bytes: int,
    sha256_hex: str,
    inline_bytes: bytes | None,
    request: Request,
    x_user_id: str,
) -> JSONResponse | None:
    """Place a stored blob into the sandbox.

    Returns a ``JSONResponse`` only when the Weixin double-lock guard denies the write.
    """
    is_weixin = has_weixin_upload_headers(request)
    lock_path = (
        sandbox.normalize_path(normalized_path)
        if hasattr(sandbox, "normalize_path")
        else normalized_path
    )
    lock_cm = (
        sandbox.path_write_lock(lock_path)
        if hasattr(sandbox, "path_write_lock")
        else contextlib.nullcontext()
    )

    if is_weixin:
        async with lock_cm:
            guard_resp = await _check_weixin_upload_guard(request, x_user_id)
            if guard_resp is not None:
                return guard_resp

            parent_dir = posixpath.dirname(normalized_path)
            tag = uuid.uuid4().hex
            stage_path = (
                f"{parent_dir}/.dalton-wx-upload-{tag}.tmp"
                if parent_dir
                else f".dalton-wx-upload-{tag}.tmp"
            )
            part_path = (
                f"{parent_dir}/.dalton-wx-part-{tag}.tmp"
                if parent_dir
                else f".dalton-wx-part-{tag}.tmp"
            )
            published = False
            try:
                if inline_bytes is not None:
                    ok = await sandbox.aupload_file_bytes(stage_path, inline_bytes)
                    if not ok:
                        raise HTTPException(status_code=500, detail="Upload failed")
                else:
                    await _write_blob_chunks_to_stage(
                        sandbox,
                        blob_obj_key=blob_obj_key,
                        stage_path=stage_path,
                        part_path=part_path,
                        total_bytes=total_bytes,
                    )

                post_guard_resp = await _check_weixin_upload_guard(request, x_user_id)
                if post_guard_resp is not None:
                    return post_guard_resp

                if inline_bytes is not None:
                    pub_cmd = (
                        f"[ ! -d {shlex.quote(normalized_path)} ] && "
                        f"mv -f {shlex.quote(stage_path)} {shlex.quote(normalized_path)}"
                    )
                else:
                    pub_cmd = _build_verify_and_publish_script(
                        stage_path,
                        normalized_path,
                        total_bytes,
                        sha256_hex,
                    )
                pub_res = await _exec_sandbox_command(
                    sandbox,
                    pub_cmd,
                    timeout=max(30, transfer_timeout_s(total_bytes)),
                )
                if not _cmd_succeeded(pub_res):
                    raise HTTPException(
                        status_code=500,
                        detail="Failed to publish staged Weixin upload",
                    )
                published = True
            finally:
                if not published:
                    try:
                        await _exec_sandbox_command(
                            sandbox,
                            f"rm -f -- {shlex.quote(stage_path)} {shlex.quote(part_path)}",
                            timeout=15,
                        )
                    except Exception as cleanup_exc:
                        logger.warning(
                            "Failed to clean up staged Weixin upload (%s): %s",
                            logged_path(stage_path),
                            cleanup_exc,
                        )
        return None

    # Non-Weixin fast path for <= 4 MiB already in hand.
    if inline_bytes is not None:
        ok = await sandbox.aupload_file_bytes(normalized_path, inline_bytes)
        if not ok:
            raise HTTPException(status_code=500, detail="Upload failed")
        return None

    # Try direct sandbox pull from object storage when supported and not Core-isolated.
    if not is_core_profile() and sandbox_pulls_from_store(sandbox) and rel_path:
        ttl_s = transfer_timeout_s(total_bytes) + 300
        signed_url = await asyncio.to_thread(
            storage.get_signed_url,
            blob_obj_key,
            ttl_s,
        )
        if signed_url:
            layout: WorkspaceLayout = owner_layout(workspace)
            item_spec = {
                "kind": "file",
                "path": rel_path,
                "size": total_bytes,
                "mode": 0o644,
                "sha256": sha256_hex,
                "url": signed_url,
            }
            results = await pull_direct(
                sandbox,
                [item_spec],
                layout=layout,
                sweep_orphans=False,
            )
            status_val = (results.get(rel_path) or {}).get("status")
            if status_val == "ok":
                return None
            if status_val != "unreachable":
                raise HTTPException(
                    status_code=500,
                    detail=f"Direct sandbox pull failed: {status_val}",
                )

    # Bounded 4 MiB chunked fallback into the sandbox.
    async with lock_cm:
        parent_dir = posixpath.dirname(normalized_path)
        tag = uuid.uuid4().hex[:16]
        stage_path = (
            f"{parent_dir}/.dalton-att-stage-{tag}.tmp"
            if parent_dir
            else f".dalton-att-stage-{tag}.tmp"
        )
        part_path = (
            f"{parent_dir}/.dalton-att-part-{tag}.tmp"
            if parent_dir
            else f".dalton-att-part-{tag}.tmp"
        )
        published = False
        try:
            await _write_blob_chunks_to_stage(
                sandbox,
                blob_obj_key=blob_obj_key,
                stage_path=stage_path,
                part_path=part_path,
                total_bytes=total_bytes,
            )
            pub_cmd = _build_verify_and_publish_script(
                stage_path,
                normalized_path,
                total_bytes,
                sha256_hex,
            )
            pub_res = await _exec_sandbox_command(
                sandbox,
                pub_cmd,
                timeout=max(30, transfer_timeout_s(total_bytes)),
            )
            if not _cmd_succeeded(pub_res):
                raise HTTPException(
                    status_code=500,
                    detail="Streamed sandbox upload verification failed",
                )
            published = True
        finally:
            if not published:
                try:
                    await _exec_sandbox_command(
                        sandbox,
                        f"rm -f -- {shlex.quote(stage_path)} {shlex.quote(part_path)}",
                        timeout=15,
                    )
                except Exception as cleanup_exc:
                    logger.warning(
                        "Failed to clean up staged channel upload (%s): %s",
                        logged_path(stage_path),
                        cleanup_exc,
                    )
    return None


async def _upload_legacy_without_storage(
    request: Request,
    *,
    sandbox: Any,
    normalized_path: str,
    upload_cap: int,
    declared_length: int | None,
    x_user_id: str,
) -> tuple[int, str, JSONResponse | None]:
    """Legacy <= 20 MiB path when main object storage is disabled (STORAGE_PROVIDER=none)."""
    async with held_bytes_budget().hold(declared_length):
        sha256_hasher = hashlib.sha256()
        buf = bytearray()
        async for raw_chunk in request.stream():
            if not raw_chunk:
                continue
            if len(buf) + len(raw_chunk) > upload_cap:
                buf.clear()
                raise _too_large_error(upload_cap)
            buf.extend(raw_chunk)
            sha256_hasher.update(raw_chunk)

        if declared_length is not None and len(buf) != declared_length:
            buf.clear()
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Attachment stream truncated: expected {declared_length} bytes, "
                    f"received {len(buf)}"
                ),
            )

        content = bytes(buf)
        buf.clear()
        total_bytes = len(content)
        sha256_hex = sha256_hasher.hexdigest()

        if has_weixin_upload_headers(request):
            lock_path = (
                sandbox.normalize_path(normalized_path)
                if hasattr(sandbox, "normalize_path")
                else normalized_path
            )
            lock_cm = (
                sandbox.path_write_lock(lock_path)
                if hasattr(sandbox, "path_write_lock")
                else contextlib.nullcontext()
            )
            async with lock_cm:
                guard_resp = await _check_weixin_upload_guard(request, x_user_id)
                if guard_resp is not None:
                    return 0, "", guard_resp
                parent_dir = posixpath.dirname(normalized_path)
                staged_path = (
                    f"{parent_dir}/.dalton-wx-upload-{uuid.uuid4().hex}.tmp"
                    if parent_dir
                    else f".dalton-wx-upload-{uuid.uuid4().hex}.tmp"
                )
                ok = await sandbox.aupload_file_bytes(staged_path, content)
                if not ok:
                    raise HTTPException(status_code=500, detail="Upload failed")
                published = False
                try:
                    post_guard = await _check_weixin_upload_guard(request, x_user_id)
                    if post_guard is not None:
                        return 0, "", post_guard
                    mv_res = await _exec_sandbox_command(
                        sandbox,
                        f"[ ! -d {shlex.quote(normalized_path)} ] && mv -f {shlex.quote(staged_path)} {shlex.quote(normalized_path)}",
                        timeout=30,
                    )
                    if not _cmd_succeeded(mv_res):
                        raise HTTPException(status_code=500, detail="Upload failed")
                    published = True
                finally:
                    if not published:
                        with contextlib.suppress(Exception):
                            await _exec_sandbox_command(
                                sandbox,
                                f"rm -f -- {shlex.quote(staged_path)}",
                                timeout=15,
                            )
            return total_bytes, sha256_hex, None

        ok = await sandbox.aupload_file_bytes(normalized_path, content)
        if not ok:
            raise HTTPException(status_code=500, detail="Upload failed")
        return total_bytes, sha256_hex, None


async def upload_channel_attachment_stream(
    *,
    request: Request,
    x_user_id: str,
    workspace_id: str,
    path: str,
    platform: str,
    filename: str | None = None,
) -> dict[str, Any] | JSONResponse:
    """Ingest a channel inbound attachment stream into main bucket and live sandbox."""
    workspace, _ = await reached_workspace_on_computer(
        workspace_id, x_user_id, need="write"
    )
    is_shared_ws = is_holder(workspace.get("user_id"))
    is_non_owner = not is_shared_ws and workspace.get("user_id") != x_user_id
    sandbox_owner_id = (
        x_user_id if is_shared_ws else str(workspace.get("user_id") or x_user_id)
    )
    blob_owner_id = str(workspace.get("user_id") or x_user_id)

    if has_weixin_upload_headers(request):
        guard_resp = await _check_weixin_upload_guard(request, x_user_id)
        if guard_resp is not None:
            return guard_resp

    if served_from_mirror(workspace.get("status")):
        raise not_running_for_upload(workspace)

    declared_length = _parse_declared_content_length(request)

    async with acquire_sandbox_to_change(
        workspace_id, sandbox_owner_id, "upload"
    ) as (sandbox, workspace):
        paths = RoutePaths.of(workspace, x_user_id)
        dest = path or filename or ""
        if not dest:
            raise HTTPException(status_code=400, detail="Destination path is required")
        req_dest = await paths.requested(dest)
        virtual = _virtual_file(req_dest)
        if virtual:
            raise HTTPException(status_code=400, detail=virtual.read_only)
        if is_non_owner and _is_non_owner_blocked_path(req_dest):
            raise HTTPException(
                status_code=403, detail="Cannot upload to system or hidden paths"
            )
        normalized = await contained_target(
            sandbox, dest, paths.work_dir, paths.previous_dirs
        )
        client_path = await paths.resolved(sandbox, normalized)
        if is_non_owner and _is_non_owner_blocked_path(client_path):
            raise HTTPException(
                status_code=403, detail="Cannot upload to system or hidden paths"
            )
        virtual_resolved = _virtual_file(client_path)
        if virtual_resolved:
            raise HTTPException(status_code=400, detail=virtual_resolved.read_only)

        upload_cap, use_blob_streaming = resolve_inbound_attachment_cap(
            platform,
            sandbox=sandbox,
        )
        if declared_length is not None and declared_length > upload_cap:
            raise _too_large_error(upload_cap)

        work_dir_prefix = paths.work_dir.rstrip("/") + "/"
        rel_path = (
            normalized[len(work_dir_prefix) :]
            if normalized.startswith(work_dir_prefix)
            else client_path.lstrip("/")
        )

        if use_blob_streaming:
            (
                total_bytes,
                sha256_hex,
                blob_obj_key,
                inline_bytes,
            ) = await _stream_request_to_blob(
                request,
                blob_owner_id=blob_owner_id,
                upload_cap=upload_cap,
                declared_length=declared_length,
            )
            guard_resp = await _materialize_blob_to_sandbox(
                sandbox,
                workspace=workspace,
                normalized_path=normalized,
                rel_path=rel_path,
                blob_obj_key=blob_obj_key,
                total_bytes=total_bytes,
                sha256_hex=sha256_hex,
                inline_bytes=inline_bytes,
                request=request,
                x_user_id=x_user_id,
            )
            if guard_resp is not None:
                return guard_resp
        else:
            total_bytes, sha256_hex, guard_resp = await _upload_legacy_without_storage(
                request,
                sandbox=sandbox,
                normalized_path=normalized,
                upload_cap=upload_cap,
                declared_length=declared_length,
                x_user_id=x_user_id,
            )
            if guard_resp is not None:
                return guard_resp

    record_fs_bytes("upload", total_bytes)
    keep_updated_after_change(workspace_id=workspace_id, user_id=x_user_id)
    effective_filename = filename or posixpath.basename(client_path)
    return {
        "workspace_id": workspace_id,
        "path": client_path,
        "size": total_bytes,
        "sha256": sha256_hex,
        "filename": effective_filename,
        "stored_in_blob": use_blob_streaming,
    }
