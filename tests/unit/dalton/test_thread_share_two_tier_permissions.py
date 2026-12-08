"""Unit tests for two-tier conversation sharing permissions (organization vs public).

Covers:
- Internal member (non-admin) x both tiers (organization with files & public text-only).
- Admin member x both tiers (organization with files & public text-only).
- External member x public tier (allowed, text-only, audiences=['public']).
- External member attempting organization tier (rejected with 403 external_member_forbidden).
- Public tier requests with allow_files/allow_download forced to False on save (model, merge, SQL, route).
- Switching organization -> public immediately clears file permissions on save.
- Legacy public shares with allow_files=True/allow_download=True in DB (even admin-owned) are blocked
  on file access (403) and masked to False in metadata & GET /share.
- Organization share viewer admission in Dalton multi-user auth mode:
  signed-out -> 401 members_only; external -> 404; internal/admin -> admitted with ThreadGrant & files.

All test doubles use ``unittest.mock.create_autospec``.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import create_autospec

from fastapi import HTTPException, Response
import pytest

from src.dalton import access_tiers, share_redaction
from src.server.app import public as public_app
from src.server.app import share_access
from src.server.app.threads import sharing as threads_sharing
from src.server.models.conversation import SharePermissions, ThreadShareRequest
from src.server.services import member_grants, share_audience
from src.server.utils import api as auth_api

WS_ID = "11111111-1111-4111-8111-111111111111"
THREAD_INT = "22222222-2222-4222-8222-222222222222"
THREAD_ADM = "33333333-3333-4333-8333-333333333333"
THREAD_EXT = "44444444-4444-4444-8444-444444444444"


@pytest.fixture(autouse=True)
def _multiuser_local_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth_api, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    monkeypatch.setattr(member_grants._THREAD, "_key", b"t" * 32)


def _wire_sharing_store(
    monkeypatch: pytest.MonkeyPatch,
    tiers: dict[str, str],
    threads: dict[str, dict[str, Any]],
) -> None:
    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(access_tiers.get_user_tier, side_effect=lambda uid, *, conn=None: tiers.get(str(uid or ""), "external")),
    )
    monkeypatch.setattr(
        auth_api,
        "require_thread_owner",
        create_autospec(auth_api.require_thread_owner, return_value=None),
    )
    monkeypatch.setattr(
        threads_sharing,
        "get_thread_by_id",
        create_autospec(threads_sharing.get_thread_by_id, side_effect=lambda tid: dict(threads[tid]) if tid in threads else None),
    )

    async def _update(tid: str, **kwargs: Any) -> dict[str, Any]:
        row = threads[tid]
        if "is_shared" in kwargs:
            row["is_shared"] = kwargs["is_shared"]
        if "share_permissions" in kwargs and kwargs["share_permissions"] is not None:
            row["share_permissions"] = dict(kwargs["share_permissions"])
        if row["is_shared"] and not row.get("share_token"):
            row["share_token"] = f"tok-{tid[:8]}"
        return dict(row)

    monkeypatch.setattr(
        threads_sharing,
        "update_thread_sharing",
        create_autospec(threads_sharing.update_thread_sharing, side_effect=_update),
    )
    monkeypatch.setattr(
        threads_sharing,
        "_record_share_change",
        create_autospec(threads_sharing._record_share_change, return_value=None),
    )
    monkeypatch.setattr(
        share_redaction,
        "post_update_thread_share_hook",
        create_autospec(share_redaction.post_update_thread_share_hook, return_value=None),
    )


def test_share_permissions_model_forces_public_no_files() -> None:
    pub = SharePermissions(audience="public", allow_files=True, allow_download=True)
    assert pub.audience == "public"
    assert pub.allow_files is False
    assert pub.allow_download is False

    org = SharePermissions(audience="organization", allow_files=True, allow_download=True)
    assert org.audience == "organization"
    assert org.allow_files is True
    assert org.allow_download is True

    org_no_dl = SharePermissions(audience="organization", allow_files=False, allow_download=True)
    assert org_no_dl.allow_files is False
    assert org_no_dl.allow_download is False


def test_atomic_sql_clause_enforces_organization_for_files() -> None:
    sets: list[str] = []
    params: list[Any] = []
    share_redaction.append_atomic_share_permissions_set(
        sets, params, {"audience": "public", "allow_files": True}, lambda v: v,
        enforce_public_no_files=True,
    )
    assert len(sets) == 1
    assert "->>'audience', 'public') = 'organization'" in sets[0]
    assert '{"allow_files": false, "allow_download": false}' in sets[0]
    assert len(params) == 4


@pytest.mark.asyncio
async def test_internal_member_can_use_both_tiers_and_files_only_on_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tiers = {"mark": "internal", "adm": "admin", "ext": "external"}
    threads = {
        THREAD_INT: {
            "conversation_thread_id": THREAD_INT,
            "workspace_id": WS_ID,
            "user_id": "mark",
            "workspace_owner_id": "mark",
            "is_shared": False,
            "share_token": None,
            "share_permissions": {},
        },
    }
    _wire_sharing_store(monkeypatch, tiers, threads)

    # GET /share offers both audiences to internal member
    initial = await threads_sharing.get_thread_share(THREAD_INT, x_user_id="mark")
    assert initial.audiences == ["public", "organization"]

    # Enable organization tier with allow_files=True, allow_download=True (non-admin!)
    org_on = await threads_sharing.update_thread_share(
        THREAD_INT,
        ThreadShareRequest(
            is_shared=True,
            permissions=SharePermissions(audience="organization", allow_files=True, allow_download=True),
        ),
        x_user_id="mark",
    )
    assert org_on.is_shared is True
    assert org_on.permissions.audience == "organization"
    assert org_on.permissions.allow_files is True
    assert org_on.permissions.allow_download is True
    assert org_on.audiences == ["public", "organization"]

    # Internal member can uncheck allow_download while keeping allow_files=True
    org_no_dl = await threads_sharing.update_thread_share(
        THREAD_INT,
        ThreadShareRequest(
            is_shared=True,
            permissions=SharePermissions(allow_download=False),
        ),
        x_user_id="mark",
    )
    assert org_no_dl.permissions.audience == "organization"
    assert org_no_dl.permissions.allow_files is True
    assert org_no_dl.permissions.allow_download is False

    # Switching from organization -> public immediately clears file permissions on save
    switched_pub = await threads_sharing.update_thread_share(
        THREAD_INT,
        ThreadShareRequest(
            is_shared=True,
            permissions=SharePermissions(audience="public"),
        ),
        x_user_id="mark",
    )
    assert switched_pub.permissions.audience == "public"
    assert switched_pub.permissions.allow_files is False
    assert switched_pub.permissions.allow_download is False
    assert threads[THREAD_INT]["share_permissions"]["allow_files"] is False
    assert threads[THREAD_INT]["share_permissions"]["allow_download"] is False

    # Attempting to enable allow_files=True while on public tier (even omitting audience) is forced to False
    forced_pub = await threads_sharing.update_thread_share(
        THREAD_INT,
        ThreadShareRequest(
            is_shared=True,
            permissions=SharePermissions(allow_files=True, allow_download=True),
        ),
        x_user_id="mark",
    )
    assert forced_pub.permissions.audience == "public"
    assert forced_pub.permissions.allow_files is False
    assert forced_pub.permissions.allow_download is False


@pytest.mark.asyncio
async def test_external_member_public_allowed_and_organization_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tiers = {"ext": "external"}
    threads = {
        THREAD_EXT: {
            "conversation_thread_id": THREAD_EXT,
            "workspace_id": WS_ID,
            "user_id": "ext",
            "workspace_owner_id": "ext",
            "is_shared": False,
            "share_token": None,
            "share_permissions": {},
        },
    }
    _wire_sharing_store(monkeypatch, tiers, threads)

    # GET /share offers only public to external member
    initial = await threads_sharing.get_thread_share(THREAD_EXT, x_user_id="ext")
    assert initial.audiences == ["public"]

    # External member CAN enable public sharing; any file flags are forced False
    pub_resp = await threads_sharing.update_thread_share(
        THREAD_EXT,
        ThreadShareRequest(
            is_shared=True,
            permissions=SharePermissions(audience="public", allow_files=True, allow_download=True),
        ),
        x_user_id="ext",
    )
    assert pub_resp.is_shared is True
    assert pub_resp.permissions.audience == "public"
    assert pub_resp.permissions.allow_files is False
    assert pub_resp.permissions.allow_download is False
    assert pub_resp.audiences == ["public"]

    # External member trying to pick organization is rejected with 403 external_member_forbidden
    with pytest.raises(HTTPException) as exc_org:
        await threads_sharing.update_thread_share(
            THREAD_EXT,
            ThreadShareRequest(
                is_shared=True,
                permissions=SharePermissions(audience="organization", allow_files=True),
            ),
            x_user_id="ext",
        )
    assert exc_org.value.status_code == 403
    assert exc_org.value.detail["code"] == "external_member_forbidden"


@pytest.mark.asyncio
async def test_legacy_public_share_with_files_enabled_is_blocked_on_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even a legacy admin-owned public share with allow_files=True, allow_download=True in DB
    cannot expose workspace files or downloads on read/access (no DB migration required)."""
    tiers = {"adm": "admin", "mark": "internal", "ext": "external"}
    legacy_public_thread = {
        "conversation_thread_id": THREAD_ADM,
        "workspace_id": WS_ID,
        "user_id": "adm",
        "owner_user_id": "adm",
        "owner_id": "adm",
        "workspace_owner_id": "adm",
        "is_shared": True,
        "share_token": "tok-legacy-pub",
        "share_permissions": {
            "audience": "public",
            "allow_files": True,
            "allow_download": True,
        },
        "title": "Legacy Public Report",
        "workspace_name": "WS",
        "root_dir": "/workspace",
        "dir_name": "WS",
        "previous_root_dirs": [],
    }
    _wire_sharing_store(monkeypatch, tiers, {THREAD_ADM: legacy_public_thread})

    # GET /share normalizes legacy public row to allow_files=False, allow_download=False
    status = await threads_sharing.get_thread_share(THREAD_ADM, x_user_id="adm")
    assert status.permissions.audience == "public"
    assert status.permissions.allow_files is False
    assert status.permissions.allow_download is False

    # Public metadata endpoint forces allow_files=False, allow_download=False
    monkeypatch.setattr(public_app, "resolve_link", create_autospec(public_app.resolve_link, return_value=None))
    monkeypatch.setattr(
        public_app,
        "get_thread_by_share_token",
        create_autospec(public_app.get_thread_by_share_token, return_value=legacy_public_thread),
    )
    meta = await public_app.get_shared_thread_metadata(
        "tok-legacy-pub",
        page_viewer=public_app.Viewer(None),
        response=Response(),
        view_as=None,
        path=None,
    )
    assert meta["permissions"] == {"allow_files": False, "allow_download": False}

    # File browsing and file download both raise 403
    monkeypatch.setattr(
        share_access,
        "get_shared_thread",
        create_autospec(share_access.get_shared_thread, return_value=legacy_public_thread),
    )
    monkeypatch.setattr(
        share_access,
        "_serving_workspace",
        create_autospec(
            share_access._serving_workspace,
            return_value=({"workspace_id": WS_ID, "user_id": "adm"}, "/workspace"),
        ),
    )
    with pytest.raises(HTTPException) as exc_files:
        await share_access.resolve_shared_files("tok-legacy-pub", require_files=True)
    assert exc_files.value.status_code == 403

    with pytest.raises(HTTPException) as exc_dl:
        await share_access.resolve_shared_files("tok-legacy-pub", require_download=True)
    assert exc_dl.value.status_code == 403


@pytest.mark.asyncio
async def test_organization_share_admission_and_file_access_in_dalton_multiuser_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tiers = {"mark": "internal", "colleague": "internal", "ext": "external"}
    org_thread = {
        "conversation_thread_id": THREAD_INT,
        "workspace_id": WS_ID,
        "user_id": "mark",
        "owner_user_id": "mark",
        "owner_id": "mark",
        "workspace_owner_id": "mark",
        "is_shared": True,
        "share_token": "tok-org-share",
        "share_permissions": {
            "audience": "organization",
            "allow_files": True,
            "allow_download": True,
        },
        "title": "Internal Analysis",
        "workspace_name": "NVDA",
        "root_dir": "/workspace",
        "dir_name": "NVDA",
        "previous_root_dirs": [],
    }
    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(access_tiers.get_user_tier, side_effect=lambda uid, *, conn=None: tiers.get(str(uid or ""), "external")),
    )
    monkeypatch.setattr(share_audience, "teams_door_open", create_autospec(share_audience.teams_door_open, return_value=False))
    monkeypatch.setattr(public_app, "resolve_link", create_autospec(public_app.resolve_link, return_value=None))
    monkeypatch.setattr(
        public_app,
        "get_thread_by_share_token",
        create_autospec(public_app.get_thread_by_share_token, return_value=org_thread),
    )
    monkeypatch.setattr(
        share_access,
        "get_thread_by_share_token",
        create_autospec(share_access.get_thread_by_share_token, return_value=org_thread),
    )
    monkeypatch.setattr(
        share_access,
        "_serving_workspace",
        create_autospec(
            share_access._serving_workspace,
            return_value=({"workspace_id": WS_ID, "user_id": "mark"}, "/workspace"),
        ),
    )

    # 1. Signed-out visitor -> 401 members_only
    with pytest.raises(HTTPException) as exc_anon:
        await public_app.get_shared_thread_metadata(
            "tok-org-share",
            page_viewer=public_app.Viewer(None),
            response=Response(),
            view_as=None,
            path=None,
        )
    assert exc_anon.value.status_code == 401
    assert exc_anon.value.detail["type"] == "members_only"

    # 2. Signed-in external member -> 404 (not admitted)
    with pytest.raises(HTTPException) as exc_ext:
        await public_app.get_shared_thread_metadata(
            "tok-org-share",
            page_viewer=public_app.Viewer("ext"),
            response=Response(),
            view_as=None,
            path=None,
        )
    assert exc_ext.value.status_code == 404

    # 3. Signed-in internal colleague -> admitted with member grant & full file/download permissions
    meta = await public_app.get_shared_thread_metadata(
        "tok-org-share",
        page_viewer=public_app.Viewer("colleague"),
        response=Response(),
        view_as=None,
        path=None,
    )
    assert meta["audience"] == "organization"
    assert meta["grant"]
    assert "serve_grant" not in meta
    assert member_grants.is_thread_grant(meta["grant"])
    assert meta["permissions"] == {"allow_files": True, "allow_download": True}

    # 4. File browsing and downloading succeed ONLY with the colleague's active session
    target = await share_access.resolve_shared_files(
        meta["grant"],
        require_files=True,
        require_download=True,
        viewer_id="colleague",
        require_session=True,
    )
    assert target.workspace_id == WS_ID

    # 5. Forwarding the colleague's grant URL to a signed-out visitor or external member is rejected (404)
    for bad_viewer in (None, "ext"):
        with pytest.raises(HTTPException) as exc_fwd:
            await share_access.resolve_shared_files(
                meta["grant"],
                require_files=True,
                viewer_id=bad_viewer,
                require_session=True,
            )
        assert exc_fwd.value.status_code == 404


@pytest.mark.asyncio
async def test_single_user_mode_blocks_public_and_legacy_missing_audience_file_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even in single-user OSS mode, public and missing-audience shares NEVER expose workspace files."""
    monkeypatch.setattr(auth_api, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "oss")

    mock_get_shared = create_autospec(share_access.get_shared_thread)
    mock_resolve_link = create_autospec(public_app.resolve_link, return_value=None)
    mock_pub_thread = create_autospec(public_app.get_thread_by_share_token)
    monkeypatch.setattr(share_access, "get_shared_thread", mock_get_shared)
    monkeypatch.setattr(public_app, "resolve_link", mock_resolve_link)
    monkeypatch.setattr(public_app, "get_thread_by_share_token", mock_pub_thread)

    for label, raw_perms in (
        ("explicit-public", {"audience": "public", "allow_files": True, "allow_download": True}),
        ("legacy-no-audience", {"allow_files": True, "allow_download": True}),
    ):
        row = {
            "conversation_thread_id": THREAD_ADM,
            "workspace_id": WS_ID,
            "user_id": "local-dev-user",
            "owner_id": "local-dev-user",
            "is_shared": True,
            "share_token": f"tok-{label}",
            "share_permissions": dict(raw_perms),
            "title": "Single User Public",
            "workspace_name": "WS",
            "root_dir": "/workspace",
            "dir_name": "WS",
            "previous_root_dirs": [],
        }
        assert await share_access.shared_thread_allows_files(row) is False

        mock_get_shared.return_value = row
        with pytest.raises(HTTPException) as exc:
            await share_access.resolve_shared_files(f"tok-{label}", require_files=True)
        assert exc.value.status_code == 403

        mock_pub_thread.return_value = row
        meta = await public_app.get_shared_thread_metadata(
            f"tok-{label}",
            page_viewer=public_app.Viewer(None),
            response=Response(),
            view_as=None,
            path=None,
        )
        assert meta["permissions"] == {"allow_files": False, "allow_download": False}

    # Organization audience remains eligible in single-user mode
    org_row = {
        "conversation_thread_id": THREAD_ADM,
        "workspace_id": WS_ID,
        "user_id": "local-dev-user",
        "owner_id": "local-dev-user",
        "is_shared": True,
        "share_token": "tok-org-oss",
        "share_permissions": {"audience": "organization", "allow_files": True, "allow_download": True},
    }
    assert await share_access.shared_thread_allows_files(org_row) is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "legacy_perms",
    [
        {"audience": "public", "allow_files": True, "allow_download": True},
        {"allow_files": True, "allow_download": True},
    ],
)
async def test_saving_legacy_public_share_omitting_permissions_clears_file_flags(
    monkeypatch: pytest.MonkeyPatch,
    legacy_perms: dict[str, Any],
) -> None:
    """Omitting ``permissions`` on POST /threads/{id}/share MUST still clear stale public file flags."""
    eff, patch = share_redaction.prepare_share_permissions_update(
        legacy_perms, None, enforce_public_no_files=True
    )
    assert eff["allow_files"] is False
    assert eff["allow_download"] is False
    assert patch == {}

    tiers = {"adm": "admin"}
    threads = {
        THREAD_ADM: {
            "conversation_thread_id": THREAD_ADM,
            "workspace_id": WS_ID,
            "user_id": "adm",
            "workspace_owner_id": "adm",
            "is_shared": True,
            "share_token": "tok-legacy",
            "share_permissions": dict(legacy_perms),
        }
    }
    _wire_sharing_store(monkeypatch, tiers, threads)

    resp = await threads_sharing.update_thread_share(
        THREAD_ADM,
        ThreadShareRequest(is_shared=True),
        x_user_id="adm",
    )
    assert resp.permissions.allow_files is False
    assert resp.permissions.allow_download is False
    assert threads[THREAD_ADM]["share_permissions"]["allow_files"] is False
    assert threads[THREAD_ADM]["share_permissions"]["allow_download"] is False


@pytest.mark.asyncio
async def test_organization_share_routes_reject_forwarded_url_without_internal_session_and_isolate_serve_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP-level test: unauthenticated/external callers holding an internal member's
    grant URL are rejected across replay & file routes; `tf1.` preview grants are
    scoped to the HTML file's directory (with 10m TTL), rejected outside that
    directory, on replay, and after expiry; PDF export mints a fresh shorter-TTL
    `tf1.` grant instead of reusing the page's grant."""
    import time
    from httpx import ASGITransport, AsyncClient
    from src.dalton import share_referenced_files, workspace_file_stream
    from src.server.app import share_files
    from src.server.app.workspace_files import serve as serve_app
    from tests.conftest import create_test_app

    tiers = {"mark": "internal", "colleague": "internal", "ext": "external"}
    org_thread = {
        "conversation_thread_id": THREAD_INT,
        "workspace_id": WS_ID,
        "user_id": "mark",
        "owner_user_id": "mark",
        "owner_id": "mark",
        "workspace_owner_id": "mark",
        "is_shared": True,
        "share_token": "tok-org-http",
        "share_permissions": {
            "audience": "organization",
            "allow_files": True,
            "allow_download": True,
        },
        "title": "Internal Analysis",
        "workspace_name": "NVDA",
        "root_dir": "/home/workspace",
        "dir_name": "NVDA",
        "previous_root_dirs": [],
    }
    workspace = {
        "workspace_id": WS_ID,
        "user_id": "mark",
        "status": "stopped",
        "dir_name": None,
        "previous_dir_names": [],
        "previous_root_dirs": [],
    }
    files_by_path: dict[str, tuple[bytes, str]] = {
        "results/q1/report.html": (b"<html><body>Q1 Internal</body></html>", "text/html"),
        "results/q1/charts/fig1.png": (b"\x89PNG\r\n\x1a\nfig1", "image/png"),
        "results/q2/other.html": (b"<html><body>Q2 Sibling</body></html>", "text/html"),
        "results/q10/prefix.html": (b"<html><body>Prefix Collision</body></html>", "text/html"),
        "results/parent.html": (b"<html><body>Parent</body></html>", "text/html"),
    }

    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(access_tiers.get_user_tier, side_effect=lambda uid, *, conn=None: tiers.get(str(uid or ""), "external")),
    )
    monkeypatch.setattr(share_audience, "teams_door_open", create_autospec(share_audience.teams_door_open, return_value=False))
    monkeypatch.setattr(public_app, "resolve_link", create_autospec(public_app.resolve_link, return_value=None))
    monkeypatch.setattr(
        public_app,
        "get_thread_by_share_token",
        create_autospec(
            public_app.get_thread_by_share_token,
            side_effect=lambda tok: dict(org_thread) if tok == "tok-org-http" else None,
        ),
    )
    monkeypatch.setattr(
        share_access,
        "get_thread_by_share_token",
        create_autospec(
            share_access.get_thread_by_share_token,
            side_effect=lambda tok: dict(org_thread) if tok == "tok-org-http" else None,
        ),
    )
    monkeypatch.setattr(
        share_access,
        "_serving_workspace",
        create_autospec(share_access._serving_workspace, return_value=(workspace, "/home/workspace")),
    )
    monkeypatch.setattr(
        share_referenced_files,
        "load_thread_message_texts",
        create_autospec(
            share_referenced_files.load_thread_message_texts,
            return_value=[
                " ".join(f"[f](__wsref__/{WS_ID}/{p})" for p in files_by_path),
            ],
        ),
    )
    monkeypatch.setattr(share_files, "warm_sandbox", create_autospec(share_files.warm_sandbox, return_value=None))
    monkeypatch.setattr(serve_app, "warm_sandbox", create_autospec(serve_app.warm_sandbox, return_value=None))
    monkeypatch.setattr(serve_app, "work_dir_for", create_autospec(serve_app.work_dir_for, return_value="/home/workspace"))
    monkeypatch.setattr(share_files, "get_vault_secrets_for_redaction", create_autospec(share_files.get_vault_secrets_for_redaction, return_value=[]))
    monkeypatch.setattr(serve_app, "get_vault_secrets_for_redaction", create_autospec(serve_app.get_vault_secrets_for_redaction, return_value=[]))
    monkeypatch.setattr(
        share_files.FilePersistenceService,
        "get_file_tree",
        create_autospec(
            share_files.FilePersistenceService.get_file_tree,
            return_value=[{"path": p} for p in sorted(files_by_path)],
        ),
    )
    monkeypatch.setattr(
        share_files.FilePersistenceService,
        "get_file_content",
        create_autospec(
            share_files.FilePersistenceService.get_file_content,
            side_effect=lambda _wid, p: (
                {
                    "path": p,
                    "content_text": files_by_path[p][0].decode("latin-1"),
                    "is_binary": files_by_path[p][1] == "image/png",
                    "mime_type": files_by_path[p][1],
                }
                if p in files_by_path
                else None
            ),
        ),
    )
    monkeypatch.setattr(
        share_files,
        "resolve_file_bytes_or_none",
        create_autospec(
            share_files.resolve_file_bytes_or_none,
            side_effect=lambda rec, *, user_id, context: files_by_path[rec["path"]][0],
        ),
    )
    monkeypatch.setattr(
        serve_app,
        "db_fallback_bytes",
        create_autospec(
            serve_app.db_fallback_bytes,
            side_effect=lambda _ws, _wid, p, _mime: files_by_path.get(p),
        ),
    )
    monkeypatch.setattr(
        workspace_file_stream,
        "shared_large_download_or_warm",
        create_autospec(workspace_file_stream.shared_large_download_or_warm, return_value=(None, None)),
    )
    captured_pdf_bases: list[str] = []

    async def _fake_render_pdf(workspace_id: str, path: str, *, visible: Any, serve_base: str, **kwargs: Any) -> Response:
        captured_pdf_bases.append(serve_base)
        return Response(content=b"%PDF-org", media_type="application/pdf")

    monkeypatch.setattr(
        share_files,
        "render_workspace_file_pdf",
        create_autospec(share_files.render_workspace_file_pdf, side_effect=_fake_render_pdf),
    )
    monkeypatch.setattr(
        public_app,
        "get_replay_thread_data",
        create_autospec(public_app.get_replay_thread_data, return_value=None),
    )

    current_viewer = {"v": auth_api.Viewer("colleague")}
    app = create_test_app(public_app.router)
    app.dependency_overrides[auth_api.get_viewer] = lambda: current_viewer["v"]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Metadata without ?path= omits serve_grant (never falls back to member grant)
        meta_resp = await client.get("/api/v1/public/shared/tok-org-http")
        assert meta_resp.status_code == 200
        meta = meta_resp.json()
        grant = meta["grant"]
        assert member_grants.is_thread_grant(grant)
        assert "serve_grant" not in meta

        # Mint a directory-scoped 10-minute tf1. serve grant for results/q1/report.html
        sg_resp = await client.post(
            f"/api/v1/public/shared/{grant}/files/serve-grant",
            json={"path": "results/q1/report.html"},
        )
        assert sg_resp.status_code == 200
        sg_payload = sg_resp.json()
        serve_grant = sg_payload["grant"]
        assert member_grants.is_thread_serve_grant(serve_grant)
        assert 0 < sg_payload["expires_in"] <= member_grants.SERVE_GRANT_TTL_SECONDS
        verified_sg = await member_grants.verify_thread_serve_grant(serve_grant)
        assert verified_sg.scope_dir == "results/q1"

        # Non-HTML file or tf1. caller cannot mint a serve grant
        assert (await client.post(f"/api/v1/public/shared/{grant}/files/serve-grant", json={"path": "results/q1/charts/fig1.png"})).status_code == 404
        assert (await client.post(f"/api/v1/public/shared/{serve_grant}/files/serve-grant", json={"path": "results/q2/other.html"})).status_code == 404

        # Internal member with matching session succeeds on file routes and PDF export
        assert (await client.get(f"/api/v1/public/shared/{grant}/files")).status_code == 200
        assert (await client.post(f"/api/v1/public/shared/{grant}/files/resolve", json={"candidates": ["results/q1/report.html"]})).status_code == 200
        assert (await client.get(f"/api/v1/public/shared/{grant}/files/read", params={"path": "results/q1/report.html"})).status_code == 200
        assert (await client.get(f"/api/v1/public/shared/{grant}/files/download", params={"path": "results/q1/report.html"})).status_code == 200
        assert (await client.get(f"/api/v1/public/shared/{grant}/files/serve/results/q1/report.html")).status_code == 200

        # PDF export from t1. AND from tf1. both mint a fresh shorter-TTL tf1. grant (never reusing page's tf1.)
        captured_pdf_bases.clear()
        assert (await client.get(f"/api/v1/public/shared/{grant}/files/serve/results/q1/report.html", params={"format": "pdf"})).status_code == 200
        assert (await client.get(f"/api/v1/public/shared/{serve_grant}/files/serve/results/q1/report.html", params={"format": "pdf"})).status_code == 200
        assert len(captured_pdf_bases) == 2
        for base in captured_pdf_bases:
            token = base.split("/shared/")[1].split("/files/serve/")[0]
            assert member_grants.is_thread_serve_grant(token)
            assert token != grant
            assert token != serve_grant
            verified_pdf = await member_grants.verify_thread_serve_grant(token)
            assert verified_pdf.scope_dir == "results/q1"
            assert verified_pdf.expires_at < verified_sg.expires_at
            assert verified_pdf.expires_at - int(time.time()) <= member_grants.PDF_SERVE_GRANT_TTL_SECONDS

        # Replay with matching internal session passes auth (reaches get_replay_thread_data -> mocked None -> 404 after auth)
        public_app.get_replay_thread_data.reset_mock()
        await client.get(f"/api/v1/public/shared/{grant}/replay")
        assert public_app.get_replay_thread_data.await_count == 1

        # HTML-preview serve_grant CANNOT open replay, list, resolve, read, or download (even for internal member)
        public_app.get_replay_thread_data.reset_mock()
        assert (await client.get(f"/api/v1/public/shared/{serve_grant}/replay")).status_code == 404
        assert public_app.get_replay_thread_data.await_count == 0
        assert (await client.get(f"/api/v1/public/shared/{serve_grant}/files")).status_code == 404
        assert (await client.post(f"/api/v1/public/shared/{serve_grant}/files/resolve", json={"candidates": ["results/q1/report.html"]})).status_code == 404
        assert (await client.get(f"/api/v1/public/shared/{serve_grant}/files/read", params={"path": "results/q1/report.html"})).status_code == 404
        assert (await client.get(f"/api/v1/public/shared/{serve_grant}/files/download", params={"path": "results/q1/report.html"})).status_code == 404

        # Unauthenticated visitor OR external member holding colleague's URLs is REJECTED on replay and all session-bound file routes
        for bad_viewer in (auth_api.Viewer(None), auth_api.Viewer("ext")):
            current_viewer["v"] = bad_viewer
            public_app.get_replay_thread_data.reset_mock()
            assert (await client.get(f"/api/v1/public/shared/{grant}/replay")).status_code == 404
            assert public_app.get_replay_thread_data.await_count == 0
            assert (await client.get(f"/api/v1/public/shared/{grant}/files")).status_code == 404
            assert (await client.post(f"/api/v1/public/shared/{grant}/files/resolve", json={"candidates": ["results/q1/report.html"]})).status_code == 404
            assert (await client.post(f"/api/v1/public/shared/{grant}/files/serve-grant", json={"path": "results/q1/report.html"})).status_code == 404
            assert (await client.get(f"/api/v1/public/shared/{grant}/files/read", params={"path": "results/q1/report.html"})).status_code == 404
            assert (await client.get(f"/api/v1/public/shared/{grant}/files/download", params={"path": "results/q1/report.html"})).status_code == 404
            assert (await client.get(f"/api/v1/public/shared/{grant}/files/serve/results/q1/report.html", headers={"Accept": "application/json"})).status_code == 404
            assert (await client.get(f"/api/v1/public/shared/{grant}/files/serve/results/q1/report.html", params={"format": "pdf"}, headers={"Accept": "application/json"})).status_code == 404
            assert (await client.get(f"/api/v1/public/shared/{serve_grant}/files/serve/results/q1/report.html", params={"format": "pdf"}, headers={"Accept": "application/json"})).status_code == 404
            assert (await client.get(f"/api/v1/public/shared/{grant}/media/ref-1")).status_code == 404

        # External member presenting their session on serve_grant inline serve is also rejected
        current_viewer["v"] = auth_api.Viewer("ext")
        assert (await client.get(f"/api/v1/public/shared/{serve_grant}/files/serve/results/q1/report.html", headers={"Accept": "application/json"})).status_code == 404

        # Bearerless iframe request on serve_grant:
        # - ALLOWS files inside the HTML's directory and subdirectories
        # - REJECTS files outside that directory (sibling, parent, prefix-collision), even when referenced in the thread
        # - REJECTS replay
        current_viewer["v"] = auth_api.Viewer(None)
        assert (await client.get(f"/api/v1/public/shared/{serve_grant}/files/serve/results/q1/report.html")).status_code == 200
        assert (await client.get(f"/api/v1/public/shared/{serve_grant}/files/serve/results/q1/charts/fig1.png")).status_code == 200
        assert (await client.get(f"/api/v1/public/shared/{serve_grant}/files/serve/results/q2/other.html", headers={"Accept": "application/json"})).status_code == 404
        assert (await client.get(f"/api/v1/public/shared/{serve_grant}/files/serve/results/q10/prefix.html", headers={"Accept": "application/json"})).status_code == 404
        assert (await client.get(f"/api/v1/public/shared/{serve_grant}/files/serve/results/parent.html", headers={"Accept": "application/json"})).status_code == 404
        assert (await client.get(f"/api/v1/public/shared/{serve_grant}/replay")).status_code == 404

        # Expired tf1. serve grant is rejected (404)
        expired_sg = await member_grants.mint_thread_serve_grant(
            "tok-org-http",
            "colleague",
            scope_dir="results/q1",
            ttl=member_grants.SERVE_GRANT_TTL_SECONDS,
            now=int(time.time()) - member_grants.SERVE_GRANT_TTL_SECONDS - 5,
        )
        assert (
            await client.get(
                f"/api/v1/public/shared/{expired_sg.token}/files/serve/results/q1/report.html",
                headers={"Accept": "application/json"},
            )
        ).status_code == 404


@pytest.mark.asyncio
async def test_public_metadata_omits_serve_grant_when_mint_fails_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """public.py MUST omit serve_grant on mint failure and NEVER fall back to member_grant.token."""
    tiers = {"mark": "internal", "colleague": "internal"}
    org_thread = {
        "conversation_thread_id": THREAD_INT,
        "workspace_id": WS_ID,
        "user_id": "mark",
        "owner_user_id": "mark",
        "owner_id": "mark",
        "workspace_owner_id": "mark",
        "is_shared": True,
        "share_token": "tok-org-mint-fail",
        "share_permissions": {"audience": "organization", "allow_files": True, "allow_download": True},
        "title": "Internal",
        "workspace_name": "NVDA",
        "root_dir": "/home/workspace",
        "dir_name": "NVDA",
        "previous_root_dirs": [],
    }
    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(access_tiers.get_user_tier, side_effect=lambda uid, *, conn=None: tiers.get(str(uid or ""), "external")),
    )
    monkeypatch.setattr(share_audience, "teams_door_open", create_autospec(share_audience.teams_door_open, return_value=False))
    monkeypatch.setattr(public_app, "resolve_link", create_autospec(public_app.resolve_link, return_value=None))
    monkeypatch.setattr(
        public_app,
        "get_thread_by_share_token",
        create_autospec(public_app.get_thread_by_share_token, return_value=dict(org_thread)),
    )
    monkeypatch.setattr(
        share_access,
        "resolve_shared_files",
        create_autospec(
            share_access.resolve_shared_files,
            return_value=share_access.SharedFileTarget(
                workspace={"workspace_id": WS_ID, "user_id": "mark", "previous_dir_names": []},
                scope=share_access.ShareScope(WS_ID, ""),
                work_dir="/home/workspace",
                allowed_paths=frozenset({"results/q1/report.html"}),
            ),
        ),
    )
    monkeypatch.setattr(
        member_grants,
        "mint_thread_serve_grant",
        create_autospec(member_grants.mint_thread_serve_grant, side_effect=RuntimeError("key store unavailable")),
    )

    meta = await public_app.get_shared_thread_metadata(
        "tok-org-mint-fail",
        page_viewer=public_app.Viewer("colleague"),
        response=Response(),
        view_as=None,
        path="results/q1/report.html",
    )
    assert member_grants.is_thread_grant(meta["grant"])
    assert "serve_grant" not in meta


@pytest.mark.asyncio
async def test_cors_preflight_allows_trusted_origin_authorization_and_preserves_iframe_cors() -> None:
    """Session-bound file serve requests allow Authorization preflight from trusted origins;
    untrusted origins are rejected; HTML iframe resource loads keep wildcard CORS without credentials."""
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from src.server.app.middleware import _CORSMiddleware

    inner = FastAPI()

    @inner.get("/api/v1/public/shared/{token}/files/serve/{path:path}")
    async def _serve(token: str, path: str) -> Response:
        return Response(
            content=b"ok",
            media_type="text/html",
            headers={"Access-Control-Allow-Origin": "*"},
        )

    inner.add_middleware(
        _CORSMiddleware,
        allow_origins=["https://app.dalton.example"],
        allow_credentials=True,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )

    async with AsyncClient(transport=ASGITransport(app=inner), base_url="http://test") as client:
        # 1. Trusted frontend origin preflight with Authorization on t1. serve route -> 200
        pre_t1 = await client.options(
            "/api/v1/public/shared/t1.tok123456789.colleague.9999999999.sig/files/serve/results/chart.png",
            headers={
                "Origin": "https://app.dalton.example",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization",
            },
        )
        assert pre_t1.status_code == 200
        assert pre_t1.headers.get("access-control-allow-origin") == "https://app.dalton.example"
        assert pre_t1.headers.get("access-control-allow-credentials") == "true"
        assert "authorization" in (pre_t1.headers.get("access-control-allow-headers") or "").lower()

        # 2. Untrusted origin preflight with Authorization on t1. serve route -> 400
        pre_evil = await client.options(
            "/api/v1/public/shared/t1.tok123456789.colleague.9999999999.sig/files/serve/results/chart.png",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization",
            },
        )
        assert pre_evil.status_code == 400

        # 3. Trusted frontend origin preflight with Authorization on tf1. (e.g. PDF export) -> 200
        pre_tf1_auth = await client.options(
            "/api/v1/public/shared/tf1.tok123456789.colleague.cTE.9999999999.sig/files/serve/results/q1/report.html",
            headers={
                "Origin": "https://app.dalton.example",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization",
            },
        )
        assert pre_tf1_auth.status_code == 200
        assert pre_tf1_auth.headers.get("access-control-allow-origin") == "https://app.dalton.example"
        assert pre_tf1_auth.headers.get("access-control-allow-credentials") == "true"
        assert "authorization" in (pre_tf1_auth.headers.get("access-control-allow-headers") or "").lower()

        # 4. Sandboxed HTML iframe (Origin: null, no Authorization) on tf1. keeps wildcard CORS without credentials
        iframe_get = await client.get(
            "/api/v1/public/shared/tf1.tok123456789.colleague.cTE.9999999999.sig/files/serve/results/q1/charts/a.png",
            headers={"Origin": "null"},
        )
        assert iframe_get.status_code == 200
        assert iframe_get.headers.get("access-control-allow-origin") == "*"
        assert "access-control-allow-credentials" not in iframe_get.headers

        iframe_pre = await client.options(
            "/api/v1/public/shared/tf1.tok123456789.colleague.cTE.9999999999.sig/files/serve/results/q1/charts/a.png",
            headers={
                "Origin": "null",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "if-none-match",
            },
        )
        assert iframe_pre.status_code == 200
        assert iframe_pre.headers.get("access-control-allow-origin") == "*"
        assert "access-control-allow-credentials" not in iframe_pre.headers


@pytest.mark.asyncio
async def test_serve_grant_preserves_trailing_space_directory_scope_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two directories differing only by a trailing space (`reports /` vs `reports/`) stay
    strictly isolated: a `tf1.` grant minted for `reports /preview.html` preserves the
    trailing space in its signed scope and CANNOT read files under `reports/`."""
    from httpx import ASGITransport, AsyncClient

    from src.dalton import share_referenced_files
    from src.server.app import share_files
    from src.server.app.workspace_files import serve as serve_app
    from tests.conftest import create_test_app

    # 1. Direct codec & containment check: trailing space (and space-only dir) is preserved
    spaced_scope = member_grants.scope_dir_for_file("reports /preview.html")
    assert spaced_scope == "reports "
    minted = await member_grants.mint_thread_serve_grant(
        "tok-space-dir",
        "colleague",
        scope_dir=spaced_scope,
    )
    assert minted.scope_dir == "reports "
    verified = await member_grants.verify_thread_serve_grant(minted.token)
    assert verified.scope_dir == "reports "
    assert verified.contains("reports /preview.html") is True
    assert verified.contains("reports /sub/fig.png") is True
    assert verified.contains("reports/preview.html") is False
    assert verified.contains("reports/secret.html") is False

    # A space-only directory name must not collapse to workspace root ("")
    only_space_scope = member_grants.scope_dir_for_file(" /preview.html")
    assert only_space_scope == " "
    only_space_grant = await member_grants.mint_thread_serve_grant(
        "tok-space-dir",
        "colleague",
        scope_dir=only_space_scope,
    )
    verified_only_space = await member_grants.verify_thread_serve_grant(only_space_grant.token)
    assert verified_only_space.scope_dir == " "
    assert verified_only_space.contains(" /preview.html") is True
    assert verified_only_space.contains("reports/secret.html") is False

    # 2. HTTP route end-to-end check: grant minted for `reports /preview.html` cannot serve `reports/*`
    tiers = {"mark": "internal", "colleague": "internal"}
    org_thread = {
        "conversation_thread_id": THREAD_INT,
        "workspace_id": WS_ID,
        "user_id": "mark",
        "owner_user_id": "mark",
        "owner_id": "mark",
        "workspace_owner_id": "mark",
        "is_shared": True,
        "share_token": "tok-space-dir",
        "share_permissions": {
            "audience": "organization",
            "allow_files": True,
            "allow_download": True,
        },
        "title": "Trailing Space Scope",
        "workspace_name": "NVDA",
        "root_dir": "/home/workspace",
        "dir_name": "NVDA",
        "previous_root_dirs": [],
    }
    workspace = {
        "workspace_id": WS_ID,
        "user_id": "mark",
        "status": "stopped",
        "dir_name": None,
        "previous_dir_names": [],
        "previous_root_dirs": [],
    }
    files_by_path: dict[str, tuple[bytes, str]] = {
        "reports /preview.html": (b"<html><body>Spaced Preview</body></html>", "text/html"),
        "reports /sub/fig.png": (b"\x89PNG\r\n\x1a\nspaced-fig", "image/png"),
        "reports/preview.html": (b"<html><body>Unspaced Preview</body></html>", "text/html"),
        "reports/secret.html": (b"<html><body>Unspaced Secret</body></html>", "text/html"),
    }

    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(
            access_tiers.get_user_tier,
            side_effect=lambda uid, *, conn=None: tiers.get(str(uid or ""), "external"),
        ),
    )
    monkeypatch.setattr(
        share_audience,
        "teams_door_open",
        create_autospec(share_audience.teams_door_open, return_value=False),
    )
    monkeypatch.setattr(
        public_app,
        "resolve_link",
        create_autospec(public_app.resolve_link, return_value=None),
    )
    monkeypatch.setattr(
        public_app,
        "get_thread_by_share_token",
        create_autospec(
            public_app.get_thread_by_share_token,
            side_effect=lambda tok: dict(org_thread) if tok == "tok-space-dir" else None,
        ),
    )
    monkeypatch.setattr(
        share_access,
        "get_thread_by_share_token",
        create_autospec(
            share_access.get_thread_by_share_token,
            side_effect=lambda tok: dict(org_thread) if tok == "tok-space-dir" else None,
        ),
    )
    monkeypatch.setattr(
        share_access,
        "_serving_workspace",
        create_autospec(
            share_access._serving_workspace,
            return_value=(workspace, "/home/workspace"),
        ),
    )
    # Reference ALL four files in the thread so allowed_paths admits both dirs,
    # proving the `tf1.` scope directory itself blocks `reports/`.
    monkeypatch.setattr(
        share_referenced_files,
        "load_thread_message_texts",
        create_autospec(
            share_referenced_files.load_thread_message_texts,
            return_value=[
                " ".join(f"[f](<__wsref__/{WS_ID}/{p}>)" for p in files_by_path),
            ],
        ),
    )
    monkeypatch.setattr(
        share_files, "warm_sandbox", create_autospec(share_files.warm_sandbox, return_value=None)
    )
    monkeypatch.setattr(
        serve_app, "warm_sandbox", create_autospec(serve_app.warm_sandbox, return_value=None)
    )
    monkeypatch.setattr(
        serve_app,
        "work_dir_for",
        create_autospec(serve_app.work_dir_for, return_value="/home/workspace"),
    )
    monkeypatch.setattr(
        share_files,
        "get_vault_secrets_for_redaction",
        create_autospec(share_files.get_vault_secrets_for_redaction, return_value=[]),
    )
    monkeypatch.setattr(
        serve_app,
        "get_vault_secrets_for_redaction",
        create_autospec(serve_app.get_vault_secrets_for_redaction, return_value=[]),
    )
    monkeypatch.setattr(
        serve_app,
        "db_fallback_bytes",
        create_autospec(
            serve_app.db_fallback_bytes,
            side_effect=lambda _ws, _wid, p, _mime: files_by_path.get(p),
        ),
    )

    current_viewer = {"v": auth_api.Viewer("colleague")}
    app = create_test_app(public_app.router)
    app.dependency_overrides[auth_api.get_viewer] = lambda: current_viewer["v"]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        meta_resp = await client.get("/api/v1/public/shared/tok-space-dir")
        assert meta_resp.status_code == 200
        t_grant = meta_resp.json()["grant"]

        sg_resp = await client.post(
            f"/api/v1/public/shared/{t_grant}/files/serve-grant",
            json={"path": "reports /preview.html"},
        )
        assert sg_resp.status_code == 200
        tf_grant = sg_resp.json()["grant"]
        assert (await member_grants.verify_thread_serve_grant(tf_grant)).scope_dir == "reports "

        # Bearerless iframe reads with the grant minted for `reports /preview.html`
        current_viewer["v"] = auth_api.Viewer(None)
        assert (
            await client.get(f"/api/v1/public/shared/{tf_grant}/files/serve/reports%20/preview.html")
        ).status_code == 200
        assert (
            await client.get(f"/api/v1/public/shared/{tf_grant}/files/serve/reports%20/sub/fig.png")
        ).status_code == 200
        assert (
            await client.get(
                f"/api/v1/public/shared/{tf_grant}/files/serve/reports/preview.html",
                headers={"Accept": "application/json"},
            )
        ).status_code == 404
        assert (
            await client.get(
                f"/api/v1/public/shared/{tf_grant}/files/serve/reports/secret.html",
                headers={"Accept": "application/json"},
            )
        ).status_code == 404
