"""
Public Share Router — Unauthenticated endpoints for shared thread access.

All endpoints use an opaque share_token instead of thread/workspace IDs.
No auth required. workspace_id is resolved server-side and never exposed.
A token resolves to a (workspace, path) scope; the file endpoints serve that
path and its subtree and nothing else, whatever path the URL asks for.

The metadata route also answers for a file or app share link, which is what
the ``/a/`` page dispatches on. It takes optional auth for that: a private
link opens for its signed-in owner and for nobody else.

This module carries the thread itself: the metadata a viewer opens and the SSE
replay, with the owner-only marks stripped out of every event by
``services/share_redaction``. What the token authorizes lives in
``share_access``, the file routes in ``share_files``, and the branded failure
page in ``share_pages``.

Endpoints:
- GET /api/v1/public/shared/{share_token}          - Thread, file or app metadata
- GET /api/v1/public/shared/{share_token}/replay    — SSE conversation replay
- GET /api/v1/public/shared/{share_token}/files     — File listing (requires allow_files)
- GET /api/v1/public/shared/{share_token}/files/read     — Read file content (requires allow_files)
- GET /api/v1/public/shared/{share_token}/files/serve/{path} — Serve file inline with sandboxed CSP (requires allow_files)
- GET /api/v1/public/shared/{share_token}/files/download — Download raw file (requires allow_download)
"""

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response  # DALTON-HOOK(external-share-guard)

from src.dalton.share_media import NoStorePublicAPIRoute  # DALTON-HOOK(share-redaction)
from src.observability import observe_replay_stream  # noqa: F401

from src.server.app.share_access import (  # DALTON-HOOK(monitors): enforce admin file access on shared threads
    LINK_NOT_FOUND,
    LinkAccess,
    get_permissions,
    get_shared_thread,  # noqa: F401
    resolve_link,
)
from src.server.database.conversation import get_thread_by_share_token
from src.server.services import member_grants
from src.server.services.account import serves_public_links
from src.server.services.share_audience import (
    ORGANIZATION,
    PUBLIC,
    admits_member,
    members_only,
    thread_audience,
)
from src.server.app.share_files import share_files_router
from src.server.app.workspace_sandbox import owner_preview, with_preview_path
from src.server.database import artifacts as artifacts_db
from src.server.database.artifacts import Artifact, Version
from src.server.database.conversation.replay_rows import get_replay_thread_data  # noqa: F401
from src.server.database.share_links import KIND_APP
from src.server.services.artifacts import grants as artifact_grants
from src.server.services.file_grants import grant_prefix, mint_file_grant, seconds_left
from src.server.services.artifacts.snapshot import (
    LegacyRefused,
    SnapshotAutoPublishPaused,  # DALTON-HOOK(colleague-access)
    SnapshotUnavailable,
    legacy_snapshot,
)
from src.server.services.preview_base import artifact_base
from src.server.services.preview_links import signed_url_expires_at
<<<<<<< HEAD
from src.server.utils.api import PageViewer, Viewer, get_viewer  # DALTON-HOOK(external-share-guard)
from src.server.utils.error_sanitization import single_line
=======
from src.server.utils.api import PageViewer, Viewer, database_unavailable
from src.utils.error_text import single_line
>>>>>>> upstream/main
from src.server.services.share_redaction import ShareRedaction

logger = logging.getLogger(__name__)

# DALTON-HOOK(share-redaction): enforce Cache-Control: no-store across all public share responses and errors
router = APIRouter(
    prefix="/api/v1/public",
    tags=["Public Sharing"],
    route_class=NoStorePublicAPIRoute,
)
# The file routes live next door and mount here, so the token prefix and the
# tag stay in one place.
router.include_router(share_files_router)
# DALTON-HOOK(share-redaction): mount controlled public shared media route
from src.dalton.share_media import public_media_router as _dalton_public_media_router

router.include_router(_dalton_public_media_router)

# =============================================================================
# METADATA
# =============================================================================


async def _latest_shared_version(artifact: Artifact | None) -> tuple[Artifact, Version]:
    """The record behind a shared file link and the version its visitors see.

    A link shared before versions has none until this first asks, which cuts
    v1 from the list the share froze, from a warm session or the stored copy,
    never waking a computer. A 404 when the link is no longer shared, its file
    is gone, or its files are past the caps (asked once, then remembered), a
    503 when that first version cannot be read now.
    """
    if artifact is None or not artifact.shared:
        raise HTTPException(status_code=404, detail=LINK_NOT_FOUND)
    if artifact.shared_seq == 0:
        try:
            artifact = await legacy_snapshot(artifact)
        except LegacyRefused:
            raise HTTPException(status_code=404, detail=LINK_NOT_FOUND) from None
        # DALTON-HOOK(colleague-access): return stable 503 error code for paused legacy shared links
        except SnapshotAutoPublishPaused:
            logger.warning(
                f"First version of shared link {artifact.code} paused pending owner confirmation"
            )
            raise HTTPException(
                status_code=503,
                detail={"code": "auto_publish_paused"},
            ) from None
        except SnapshotUnavailable as e:
            logger.warning(
                f"First version of shared link {artifact.code} unavailable: "
                f"{single_line(str(e))}"
            )
            raise HTTPException(status_code=503, detail="File unavailable") from None
        if not artifact.shared:
            raise HTTPException(status_code=404, detail=LINK_NOT_FOUND)
    # The revision and the seq come from one read of the row, so the grant
    # minted from them names a version the row named at that revision. Never
    # ``latest_seq``: a kept record's turns cut versions for its owner alone.
    shared = await artifacts_db.get_version(artifact.artifact_id, artifact.shared_seq)
    if shared is None:
        raise HTTPException(status_code=503, detail="File unavailable")
    return artifact, shared


async def _file_metadata(access: LinkAccess, viewer_id: str | None) -> dict[str, Any]:
    """A file link: the live file to its owner, the shared version to anyone
    else.

    The owner reads and comments on the file as it is now, framed through the
    workspace file grant. A visitor gets a grant for one version at the link's
    current revision, which each of its files is checked against, so an
    unshare or the next Update ends it and the page asks here again.
    """
    link = access.link
    if access.owner:
        grant = await mint_file_grant(link.workspace_id)
        return {
            "kind": "file",
            "access": "owner",
            "artifact_id": link.artifact_id,
            "workspace_id": link.workspace_id,
            "name": link.display_title,
            "path": link.path,
            "shared": link.shared,
            "latest_seq": link.artifact.latest_seq if link.artifact else 0,
            "shared_seq": link.artifact.shared_seq if link.artifact else 0,
            "frame_base": grant_prefix(grant),
            "expires_in": seconds_left(grant.expires_at),
        }

    # DALTON-HOOK(monitors): serve colleague/team shared non-HTML documents via Dalton grant
    if not link.shared and access.member and link.artifact_id and viewer_id:
        from src.dalton.monitors.shared_documents import build_shared_document_file_metadata

        return await build_shared_document_file_metadata(link.artifact_id, viewer_id)
    artifact, latest = await _latest_shared_version(link.artifact)
    seq = latest.seq
    if access.member:
        # Bound to this member, and judged again on every frame request.
        visitor = await member_grants.mint_file_grant(
            link.code, artifact.artifact_id, revision=artifact.revision, seq=seq,
            viewer_id=viewer_id or "",
        )
    else:
        visitor = await artifact_grants.mint_artifact_share_grant(
            link.code, artifact.artifact_id, revision=artifact.revision, seq=seq
        )
    base = artifact_base()
    entry = latest.entry_path
    return {
        "kind": "file",
        "access": "public",
        "audience": ORGANIZATION if access.member else PUBLIC,
        "artifact_id": artifact.artifact_id,
        "name": entry.rsplit("/", 1)[-1],
        "path": entry,
        "title": latest.title,
        "seq": seq,
        "frame_base": (
            base.artifact_url(artifact.artifact_id, visitor.token)
            if base
            else artifact_grants.grant_prefix(visitor)
        ),
        "isolated": base is not None,
        "expires_in": seconds_left(visitor.expires_at),
    }


async def _link_metadata(
    access: LinkAccess, user_id: str | None, path: str | None
) -> dict[str, Any]:
    """What the ``/a/`` page renders for a link ``resolve_link`` admitted.

    ``expires_in`` is how many seconds the credential in ``url`` or
    ``frame_base`` has left, so the page renews it just before rather than on
    a timer.
    """
    link = access.link
    if link.kind == KIND_APP:
        # An app link is never shared, so only its owner is ever here.
        preview = await owner_preview(link.workspace_id, user_id, link.port)
        return {
            "kind": "app",
            "title": link.display_title,
            # With the URL, so the page keys the owner's grant by the command
            # this URL's app was started with and by no earlier one.
            "command_key": preview.command_key,
            "url": with_preview_path(preview.url, path or link.path),
            "expires_in": seconds_left(await signed_url_expires_at(preview.url)),
        }
    return await _file_metadata(access, user_id)


@router.get("/shared/{share_token}")
async def get_shared_thread_metadata(
    share_token: str,
    page_viewer: PageViewer,
    response: Response,
    view_as: str | None = Query(None, alias="as"),
    path: str | None = Query(None),
):
    """Metadata for a shared thread, file or app. Auth is optional.

    ``?as=visitor`` drops the viewer, so the owner sees exactly what a visitor
    sees, a private link included. ``?path=`` opens an app at a page other
    than its entry, which is how an old preview URL keeps its suffix. A token
    that is not a link is a thread token and answers as it always has.
    """
    # The answer depends on the bearer and can carry the owner's grant, so no
    # cache between here and the browser may hand it to the next visitor.
    response.headers["Cache-Control"] = "no-store"
    viewer = Viewer(None) if view_as == "visitor" else page_viewer
    member_grant = None
    try:
        access = await resolve_link(share_token, user_id=viewer.user_id)
        if access is None:
            thread, member_grant = await _shared_thread_for(share_token, viewer.user_id)
    except HTTPException as e:
        # Not found is said only to a viewer the keys could check. Any other
        # may be the owner or a member, and a private link and an unknown
        # code must still answer alike, so both wait for the keys.
        if e.status_code in (401, 404) and viewer.unconfirmed is not None:
            raise viewer.unconfirmed from None
        # A suspended account reads as signed out, yet signing in again
        # would open nothing: not found, as for any other non-member.
        if e.status_code == 401 and viewer.suspended:
            raise HTTPException(status_code=404, detail=LINK_NOT_FOUND) from None
        raise
    if access is not None:
        return await _link_metadata(access, viewer.user_id, path)

    # DALTON-HOOK(share-redaction): compute authoritative effective permissions & safe metadata fields
    from src.dalton.share_redaction import prepare_public_thread_metadata

    meta_fields = await prepare_public_thread_metadata(thread, response)
    # DALTON-HOOK(external-share-guard): only mint a directory-scoped HTML preview grant when an allowed HTML path is specified; never fall back to member_grant.token
    serve_grant = None
    if member_grant is not None and path and meta_fields.get("allow_files"):
        try:
            from src.server.app.share_access import resolve_shared_files
            from src.server.app.workspace_files.serve import _has_traversal
            from src.server.preview_proxy.page_bridge import is_html
            from src.server.services.workspace_file_containment import contained_relative_path
            from src.server.services.workspace_files import previous_dir_names_of
            from src.utils.mime import resolve_content_type

            if not _has_traversal(path):
                target = await resolve_shared_files(
                    member_grant.token,
                    require_files=True,
                    viewer_id=member_grant.viewer_id,
                    require_session=True,
                )
                normalized_path = contained_relative_path(
                    path, target.work_dir, previous_dir_names_of(target.workspace)
                )
                if (
                    normalized_path is not None
                    and target.visible(normalized_path)
                    and is_html(resolve_content_type(normalized_path))
                ):
                    serve_grant = await member_grants.mint_thread_serve_grant(
                        member_grant.share_token,
                        member_grant.viewer_id,
                        scope_dir=member_grants.scope_dir_for_file(normalized_path),
                    )
        except Exception:
            logger.debug("Skipping HTML preview serve_grant on metadata read", exc_info=True)
            serve_grant = None
    members = (
        {
            "audience": ORGANIZATION,
            # Stands in for the token on the replay and file routes.
            "grant": member_grant.token,
            # DALTON-HOOK(external-share-guard): file-only preview grant, never the replay grant.
            **({"serve_grant": serve_grant.token} if serve_grant is not None else {}),
            "expires_in": seconds_left(member_grant.expires_at),
        }
        if member_grant is not None
        else {}
    )

    return {
        **members,
        "kind": "thread",
        "thread_id": str(thread["conversation_thread_id"]),
        "title": meta_fields["title"],
        "msg_type": thread.get("msg_type"),
        "created_at": thread.get("created_at"),
        "updated_at": thread.get("updated_at"),
        "workspace_name": meta_fields["workspace_name"],
        # The transcript's absolute paths are spelled with these, so the viewer
        # reads them as workspace paths the way the owner does. A turn from
        # before a move spells them under a root the workspace has left, which
        # only opens a file, and which this thread may never show, so those
        # roots go only with the files. Former folder names stay out: they are
        # old workspace names the share never showed, and the file routes
        # still fold them.
        "root_dir": meta_fields["root_dir"],
        "previous_root_dirs": meta_fields["previous_root_dirs"],
        "dir_name": meta_fields["dir_name"],
        # DALTON-HOOK(monitors): masked allow_files / allow_download for non-admin historical shares
        "permissions": {
            "allow_files": meta_fields["allow_files"],
            "allow_download": meta_fields["allow_download"],
        },
    }


async def _shared_thread_for(
    share_token: str, viewer_id: str | None
) -> tuple[dict[str, Any], member_grants.ThreadGrant | None]:
    """The thread a token opens for this viewer, with the grant a member's
    page carries to the replay and file routes. A link that opens to anyone
    answers as ``get_shared_thread`` does; a members-only one asks a
    signed-out visitor to sign in and is not found by a non-member."""
    thread = await get_thread_by_share_token(share_token)
    if not thread:
        raise HTTPException(status_code=404, detail=LINK_NOT_FOUND)
    owner_id = thread.get("owner_id")
    if thread_audience(get_permissions(thread)) != ORGANIZATION:
        if not await serves_public_links(owner_id):
            raise HTTPException(status_code=404, detail=LINK_NOT_FOUND)
        return thread, None
    if viewer_id is None:
        raise members_only()
    if not member_grants.can_hold(viewer_id) or not await admits_member(
        viewer_id, owner_id
    ):
        raise HTTPException(status_code=404, detail=LINK_NOT_FOUND)
    return thread, await member_grants.mint_thread_grant(share_token, viewer_id)


# =============================================================================
# REPLAY
# =============================================================================


@router.get("/shared/{share_token}/replay")
async def replay_shared_thread(
    share_token: str,
    before_turn: int | None = Query(None, ge=0),
    # DALTON-HOOK(external-share-guard): resolve active viewer session so organization replay cannot rely solely on URL grants
    page_viewer: Viewer = Depends(get_viewer),
):
    """Replay a shared thread as SSE. No auth required."""
    # DALTON-HOOK(share-redaction): delegate public replay SSE pipeline to Dalton orchestrator
    from src.dalton.share_redaction import build_public_replay_response

    viewer_id = page_viewer.user_id if isinstance(page_viewer, Viewer) else None
    return await build_public_replay_response(
        share_token, before_turn=before_turn, viewer_id=viewer_id
    )


def _shared_user_message(redaction: ShareRedaction, data: dict[str, Any]) -> dict[str, Any]:
    """A turn's user message as a viewer may read it.

    The run ids stay out: they exist for the owner's report-back catch-up and
    report rows, neither of which a public viewer has.
    """
    content, metadata = redaction.query(
        {
            "type": data.get("query_type"),
            "content": data.get("content"),
            "metadata": data.get("metadata"),
        }
    )
    return {
        **{k: v for k, v in data.items() if k not in ("run_id", "report_run_id")},
        "content": content,
        "metadata": metadata,
    }
