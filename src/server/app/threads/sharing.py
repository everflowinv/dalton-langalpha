"""Public thread sharing: toggle share state and read share status.

A shared workspace's thread is shared by its members, as its owner shares a
personal one, as far as the workspace's managers allow
(``shared_workspaces.share_out``); who its link may open to is judged by the
holder's organization, as its visitors are (members of it only, never
anyone)."""

import json
from datetime import datetime, timezone
from typing import Annotated  # DALTON-HOOK(share-redaction)


from fastapi import HTTPException, Query

# DALTON-HOOK(colleague-dispatch): auth_api module import and tier checks for sharing guards
from src.server.utils import api as auth_api
from src.server.utils.api import (
    CurrentUserId,
)
from src.server.models.conversation import (
    SharePermissions,
    ShareRedactionSummary,  # DALTON-HOOK(share-redaction)
    ThreadShareRequest,
    ThreadShareResponse,
)
from src.dalton.access_tiers import get_user_tier as _default_get_user_tier
from src.dalton.settings import (
    is_dalton_multiuser_auth_enabled as _default_is_dalton_multiuser_auth_enabled,
    is_dalton_supabase_auth_enabled as _default_is_dalton_supabase_auth_enabled,
)
from src.server.database.conversation import (
    get_thread_by_id,
    update_thread_sharing,  # noqa: F401
)
from src.server.services import activity
from src.server.services.activity import Action
from src.server.services.share_audience import (
    ORGANIZATION,
    PUBLIC,  # DALTON-HOOK(external-share-guard)
    offered,
    refuse_public_link_of,
    require_members_audience,
    thread_audience,
)
from src.server.services.shared_workspaces import access as shared_access
from src.server.services.shared_workspaces.share_out import refuse_link_change
from ._deps import router

# DALTON-HOOK(external-share-guard): two-tier thread sharing policy:
# - internal/admin members may share with organization (files allowed) or public (text only);
# - external members may only create public links (text only) and cannot choose organization.
EXTERNAL_ORG_SHARE_FORBIDDEN_DETAIL = "外部成员仅支持创建公开分享链接"
PUBLIC_THREAD_FILES_FORBIDDEN_DETAIL = "仅内部成员可在内部可见对话分享中开启工作区文件访问"
get_user_tier = _default_get_user_tier
is_dalton_supabase_auth_enabled = _default_is_dalton_supabase_auth_enabled
is_dalton_multiuser_auth_enabled = _default_is_dalton_multiuser_auth_enabled
_default_offered = offered


def _resolve_tier_fn():
    from src.dalton import access_tiers as _access_tiers
    from src.dalton import sharing as _dalton_sharing

    if get_user_tier is not _default_get_user_tier:
        return get_user_tier
    if _access_tiers.get_user_tier is not _default_get_user_tier:
        return _access_tiers.get_user_tier
    if _dalton_sharing.get_user_tier is not _default_get_user_tier:
        return _dalton_sharing.get_user_tier
    return _default_get_user_tier


def _is_multiuser_auth_active() -> bool:
    # DALTON-HOOK(colleague-dispatch): enable thread sharing guards across both supabase and local modes
    if is_dalton_supabase_auth_enabled is not _default_is_dalton_supabase_auth_enabled:
        return bool(is_dalton_supabase_auth_enabled()) or is_dalton_multiuser_auth_enabled()
    return is_dalton_multiuser_auth_enabled()


def _is_two_tier_policy_active() -> bool:
    return _is_multiuser_auth_active() or _resolve_tier_fn() is not _default_get_user_tier


async def _require_internal_for_org_share(user_id: str | None) -> None:
    """Reject external members from choosing the organization audience."""
    tier_fn = _resolve_tier_fn()
    if not _is_multiuser_auth_active() and tier_fn is _default_get_user_tier:
        return
    if await tier_fn(user_id) not in ("admin", "internal"):
        from src.dalton.auth_guards import raise_external_member_forbidden

        raise_external_member_forbidden(EXTERNAL_ORG_SHARE_FORBIDDEN_DETAIL)


# DALTON-HOOK(external-share-guard): gate workspace file access and offered audiences by internal/external tier
async def _require_internal_for_share_files(user_id: str | None) -> None:
    """Reject non-internal callers from enabling workspace file access on shared threads."""
    tier_fn = _resolve_tier_fn()
    if not _is_multiuser_auth_active() and tier_fn is _default_get_user_tier:
        return
    if await tier_fn(user_id) not in ("admin", "internal"):
        from src.dalton.auth_guards import raise_external_member_forbidden

        raise_external_member_forbidden(PUBLIC_THREAD_FILES_FORBIDDEN_DETAIL)


# DALTON-HOOK(external-share-guard): offer both audiences to internal/admin and public-only to external
async def _offered_thread_audiences(owner_id: str, user_id: str | None, current: str):
    if not _is_two_tier_policy_active():
        return await offered(owner_id, current)
    tier_fn = _resolve_tier_fn()
    if await tier_fn(user_id) not in ("admin", "internal"):
        return [PUBLIC]
    if offered is not _default_offered:
        return await offered(owner_id, current)
    from src.server.database.shared_workspaces import is_holder
    from src.server.services.membership import teams_door_open

    if teams_door_open():
        return await offered(owner_id, current)
    if is_holder(owner_id):
        return [ORGANIZATION]
    return [PUBLIC, ORGANIZATION]


# =============================================================================
# THREAD SHARING
# =============================================================================


def _perms(perms) -> dict:
    if isinstance(perms, str):
        perms = json.loads(perms)
    return perms if isinstance(perms, dict) else {}


def _share_flags(perms) -> dict[str, bool]:
    """What a link lets a visitor do, its yes-or-no permissions only."""
    return {k: v for k, v in _perms(perms).items() if isinstance(v, bool)}


def _record_share_change(
    user_id: str, thread_id: str, thread: dict, updated: dict
) -> None:
    """Record what the request changed about the thread's link: turned on,
    turned off, or, on a link already on, which permissions moved. Asking
    for what already stands records nothing."""
    was_on, is_on = bool(thread.get("is_shared")), bool(updated.get("is_shared"))
    after = _share_flags(updated.get("share_permissions"))
    if is_on and not was_on:
        action, detail = Action.THREAD_LINK_ON, after
        if thread_audience(updated.get("share_permissions")) == ORGANIZATION:
            detail = {**after, "audience": ORGANIZATION}
    elif was_on and not is_on:
        action, detail = Action.THREAD_LINK_OFF, after
    elif is_on:
        before_perms = _perms(thread.get("share_permissions"))
        after_perms = _perms(updated.get("share_permissions"))
        before = _share_flags(before_perms)
        detail = {k: v for k, v in after.items() if before.get(k, False) != v}
        # The folder a link opens is a path, so only that it moved is kept.
        if before_perms.get("root_path") != after_perms.get("root_path"):
            detail["root_path_changed"] = True
        if thread_audience(before_perms) != thread_audience(after_perms):
            detail["audience"] = thread_audience(after_perms)
        if not detail:
            return
        action = Action.THREAD_LINK_PERMISSIONS_CHANGED
    else:
        return
    activity.record(
        user_id, action, resource=("thread", thread_id), thread_id=thread_id,
        workspace_id=updated.get("workspace_id") or thread.get("workspace_id"),
        detail=detail,
    )


async def _authorize_thread_share(thread_id: str, user_id: str):
    """Bridge Dalton thread ownership checks and upstream shared-workspace access."""
    # --- DALTON-HOOK(colleague-dispatch): begin ---
    from src.server.database.shared_workspaces import is_holder
    from src.server.services.membership import teams_door_open
    from src.server.services.shared_workspaces.access import Access

    if not _is_multiuser_auth_active():
        return await shared_access.thread_access(thread_id, user_id)
    if teams_door_open():
        from src.server.database.conversation import get_thread_auth_meta

        meta = await get_thread_auth_meta(thread_id)
        if meta is not None and is_holder(meta["user_id"]):
            return await shared_access.thread_access(thread_id, user_id, meta=meta)
    await auth_api.require_thread_owner(thread_id, user_id)
    return Access(user_id)
    # --- DALTON-HOOK(colleague-dispatch): end ---


@router.post("/{thread_id}/share", response_model=ThreadShareResponse)
async def update_thread_share(
    thread_id: str,
    request: ThreadShareRequest,
    x_user_id: CurrentUserId,
):
    """Toggle sharing for a thread and update permissions and audience.

    ``public_links`` governs only a link that opens to anyone; the members
    audience is asked of the owner's account instead, and only when chosen.
    """
    access = await _authorize_thread_share(thread_id, x_user_id)
    owner_id = access.owner_id
    await refuse_link_change(access)

    thread = await get_thread_by_id(thread_id)
    if not thread:
        raise HTTPException(status_code=404, detail="Thread not found")

    # DALTON-HOOK(colleague-dispatch): public thread sharing requires owning both thread and workspace
    if _is_multiuser_auth_active():
        ws_owner = thread.get("workspace_owner_id")
        if ws_owner and str(ws_owner) != str(x_user_id):
            raise HTTPException(status_code=403, detail="Forbidden")

    # DALTON-HOOK(external-share-guard): external members may create public links (no files)
    # and cannot choose organization; when stopping sharing (is_shared=False), ignore any
    # accompanying permissions payload for external callers so legacy requests turn off cleanly.
    two_tier_active = _is_two_tier_policy_active()
    if request.is_shared:
        effective_req_permissions = request.permissions
    else:
        tier_fn = _resolve_tier_fn()
        if two_tier_active and await tier_fn(x_user_id) == "external":
            effective_req_permissions = None
        else:
            effective_req_permissions = request.permissions

    chosen = (
        effective_req_permissions.audience
        if effective_req_permissions is not None
        and "audience" in effective_req_permissions.model_fields_set
        else thread_audience(_perms(thread.get("share_permissions")))
    )
    if chosen == ORGANIZATION:
        # DALTON-HOOK(external-share-guard): internal/admin members may select organization audience in Dalton multi-user mode; external members are rejected
        if two_tier_active:
            await _require_internal_for_org_share(x_user_id)
            from src.server.services.membership import teams_door_open

            if (
                teams_door_open()
                and effective_req_permissions is not None
                and "audience" in effective_req_permissions.model_fields_set
            ):
                await require_members_audience(owner_id)
        elif (
            effective_req_permissions is not None
            and "audience" in effective_req_permissions.model_fields_set
        ):
            await require_members_audience(owner_id)
    elif request.is_shared:
        await refuse_public_link_of(owner_id)

    # Build update kwargs
    kwargs: dict = {"is_shared": request.is_shared}

    if request.is_shared:
        kwargs["shared_at"] = datetime.now(timezone.utc)

    # Merge permissions: start from existing, overlay provided fields
    existing_perms = thread.get("share_permissions") or {}
    if isinstance(existing_perms, str):
        existing_perms = json.loads(existing_perms)

    # DALTON-HOOK(share-redaction): merge permissions, enforce internal/public file rules, atomically update & warm/summarize
    from src.dalton.share_redaction import apply_share_update_request

    updated, perms, summary_dict = await apply_share_update_request(
        thread_id, existing_perms, effective_req_permissions,
        is_shared=request.is_shared, shared_at=kwargs.get("shared_at"),
        x_user_id=x_user_id, require_admin_fn=_require_internal_for_share_files,
        enforce_public_no_files=True,
    )
    _record_share_change(x_user_id, thread_id, thread, updated)
    share_token = updated.get("share_token")

    return ThreadShareResponse(
        is_shared=updated["is_shared"],
        share_token=share_token if updated["is_shared"] else None,
        share_url=f"/s/{share_token}" if updated["is_shared"] and share_token else None,
        permissions=SharePermissions(**(perms if isinstance(perms, dict) else {})),
        # DALTON-HOOK(external-share-guard): expose organization + public to internal/admin and public-only to external
        audiences=await _offered_thread_audiences(owner_id, x_user_id, thread_audience(_perms(perms))),
        redaction_summary=ShareRedactionSummary(**summary_dict) if summary_dict is not None else None,
    )


@router.get("/{thread_id}/share", response_model=ThreadShareResponse)
async def get_thread_share(
    thread_id: str,
    x_user_id: CurrentUserId,
    # DALTON-HOOK(share-redaction): on-demand DB-only summary when share panel opens
    include_summary: Annotated[bool, Query()] = False,
):
    """Get current share status and permissions for a thread."""
    owner_id = (await _authorize_thread_share(thread_id, x_user_id)).owner_id

    thread = await get_thread_by_id(thread_id)
    if not thread:
        raise HTTPException(status_code=404, detail="Thread not found")

    # DALTON-HOOK(colleague-dispatch): public thread sharing requires owning both thread and workspace
    if _is_multiuser_auth_active():
        ws_owner = thread.get("workspace_owner_id")
        if ws_owner and str(ws_owner) != str(x_user_id):
            raise HTTPException(status_code=403, detail="Forbidden")

    share_token = thread.get("share_token")
    is_shared = thread.get("is_shared", False)
    perms = thread.get("share_permissions") or {}
    if isinstance(perms, str):
        perms = json.loads(perms)

    # DALTON-HOOK(share-redaction): normalize stored permissions & load DB-only summary only when requested
    from src.dalton.share_redaction import maybe_summarize_thread_share_redaction, normalize_merged_share_permissions

    perms = normalize_merged_share_permissions(
        perms, None, enforce_public_no_files=True
    )
    summary_dict = await maybe_summarize_thread_share_redaction(thread_id, include_summary)
    summary_obj = ShareRedactionSummary(**summary_dict) if summary_dict is not None else None

    return ThreadShareResponse(
        is_shared=is_shared,
        share_token=share_token if is_shared else None,
        share_url=f"/s/{share_token}" if is_shared and share_token else None,
        permissions=SharePermissions(**(perms if isinstance(perms, dict) else {})),
        # DALTON-HOOK(external-share-guard): expose organization + public to internal/admin and public-only to external
        audiences=await _offered_thread_audiences(owner_id, x_user_id, thread_audience(_perms(perms))),
        redaction_summary=summary_obj,
    )
