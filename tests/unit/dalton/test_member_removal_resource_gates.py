"""Unit tests for Lane 245 Step 1b: member-removal resource gates across channels,
monitors, shared documents, public/organization links, artifact preview proxy,
chat upload sandbox relay, and automation scheduler claim.

All test doubles use ``unittest.mock.create_autospec`` and make no real DB/network calls.
"""

from __future__ import annotations

import hashlib
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from psycopg import AsyncConnection, AsyncCursor
from starlette.datastructures import Headers

from src.config import settings as app_settings
from src.dalton import access_tiers as access_tiers_mod
from src.dalton.app import channels_router as ch_router_mod
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.database import channel_gateway as channel_gateway_db
from src.dalton.database import chat_uploads as db_chat_uploads
from src.dalton.database import member_removals as member_removals_db
from src.dalton.settings import get_dalton_config
from src.dalton.monitors import db as monitor_db
from src.dalton.monitors import grants as monitor_grants
from src.dalton.monitors import permissions as monitor_perms
from src.dalton.monitors import service as monitor_service
from src.dalton.monitors import shared_documents as shared_docs
from src.dalton.monitors import verify as monitor_verify
from src.dalton.monitors.models import MonitorDataEntry, MonitorRecord, SharedDocumentRecord
from src.dalton import chat_upload_storage as chat_storage
from src.dalton.services import chat_uploads as chat_uploads_svc
from src.dalton.services import member_removal_state as removal_state
from src.server.database import artifacts as artifacts_db
from src.server.database import automation as auto_db
from src.server.database import backend_drain
from src.server.database.artifacts import versions as artifact_versions_db
from src.server.database.artifacts.versions import StoredVersionFile
from src.server.preview_proxy import artifacts as proxy_artifacts
from src.server.services import account as account_service
from src.server.services import share_audience
from src.server.services.account_contract import Org
from src.server.services.artifacts import grants as artifact_grants
from src.server.services.member_grants import _FILE as _MEMBER_GRANT_CODEC, mint_file_grant
from src.server.services.policy import PUBLIC_LINKS, merge as merge_policy
from src.server.services.shared_workspaces.access import Access

pytestmark = pytest.mark.real_member_removal_ledger

ADMIN_ID = "11111111-aaaa-4111-8111-111111111111"
OWNER_ID = "22222222-bbbb-4222-8222-222222222222"
VIEWER_ID = "33333333-cccc-4333-8333-333333333333"
WORKSPACE_ID = "44444444-dddd-4444-8444-444444444444"
ARTIFACT_ID = "55555555-eeee-4555-8555-555555555555"
MONITOR_ID = "66666666-ffff-4666-8666-666666666666"
DOC_ID = "77777777-aaaa-4777-8777-777777777777"
SHARED_HOLDER_ID = "shared-88888888-bbbb-4888-8888-888888888888"
TEST_SERVICE_TOKEN = "svc-step1b-resource-gates-token-at-least-32-chars!"
BLOCKING_PHASES = ("transferring", "sealed", "trashed", "purging")
HIDDEN_PHASES = ("sealed", "trashed", "purging")
NON_BLOCKING_PHASES = ("restored",)
# Settled removals (a finished purge or transfer): the old UUID stays blocked for good.
SETTLED_PHASES = ("purged", "completed")


class FakeRemovalLedger:
    """In-memory ledger controlling ``member_removals_db.get_active_removal_phase``."""

    def __init__(self) -> None:
        self.phases: dict[str, str] = {}
        self.raise_error: Exception | None = None
        self.calls: list[str] = []

    def set_phase(self, user_id: str, phase: str | None) -> None:
        if phase is None:
            self.phases.pop(user_id, None)
        else:
            self.phases[user_id] = phase
        removal_state.invalidate_member_removal_cache(user_id)

    def clear(self) -> None:
        self.phases.clear()
        self.raise_error = None
        removal_state.reset_member_removal_cache_for_test()

    async def get_active_removal_phase(
        self, user_id: str, *, conn: Any = None
    ) -> str | None:
        self.calls.append(user_id)
        if self.raise_error is not None:
            raise self.raise_error
        phase = self.phases.get(str(user_id or "").strip())
        # As the real query: the active phases and the settled ones block the UUID.
        if phase in member_removals_db.UUID_BLOCKING_PHASE_SET:
            return phase
        return None


@pytest.fixture
def fake_ledger(monkeypatch: pytest.MonkeyPatch) -> FakeRemovalLedger:
    ledger = FakeRemovalLedger()
    removal_state.reset_member_removal_cache_for_test()
    monkeypatch.setattr(
        member_removals_db,
        "get_active_removal_phase",
        create_autospec(
            member_removals_db.get_active_removal_phase,
            side_effect=ledger.get_active_removal_phase,
        ),
    )
    return ledger


def _make_request(headers: dict[str, str] | None = None) -> Request:
    req = create_autospec(Request, instance=True)
    req.headers = Headers(headers or {})
    req.scope = {
        "type": "http",
        "headers": [
            (k.lower().encode("latin-1"), v.encode("latin-1"))
            for k, v in (headers or {}).items()
        ],
        "state": {},
    }
    return req


def _make_monitor(
    *,
    owner_user_id: str = OWNER_ID,
    visibility: str = "public",
    slug: str = "nvda-tracker",
    published_seq: int = 2,
    last_verified_seq: int | None = 2,
    member_user_ids: tuple[str, ...] = (),
) -> MonitorRecord:
    now = datetime.now(timezone.utc)
    return MonitorRecord(
        monitor_id=MONITOR_ID,
        slug=slug,
        artifact_id=ARTIFACT_ID,
        artifact_code="art-code-1",
        workspace_id=WORKSPACE_ID,
        entry_path="dashboard/index.html",
        owner_user_id=owner_user_id,
        owner_name="Owner",
        owner_email="owner@example.com",
        title="NVDA Tracker",
        category="equity",
        sort_order=0,
        visibility=visibility,  # type: ignore[arg-type]
        member_user_ids=member_user_ids,
        published_seq=published_seq,
        last_verified_seq=last_verified_seq,
        keep_updated=False,
        source_kind="workspace",
        source_ref=None,
        acl_revision=1,
        created_at=now,
        updated_at=now,
    )


def _make_shared_doc(
    *,
    owner_user_id: str = OWNER_ID,
    visibility: str = "company",
    published_seq: int = 1,
    member_user_ids: tuple[str, ...] = (),
) -> SharedDocumentRecord:
    now = datetime.now(timezone.utc)
    return SharedDocumentRecord(
        doc_id=DOC_ID,
        artifact_id=ARTIFACT_ID,
        artifact_code="doc-code-1",
        workspace_id=WORKSPACE_ID,
        entry_path="reports/memo.md",
        owner_user_id=owner_user_id,
        owner_name="Owner",
        owner_email="owner@example.com",
        title="Q4 Memo",
        visibility=visibility,  # type: ignore[arg-type]
        member_user_ids=member_user_ids,
        published_seq=published_seq,
        keep_updated=False,
        acl_revision=1,
        created_at=now,
        updated_at=now,
    )


def _make_stored_file(
    *,
    user_id: str = OWNER_ID,
    owner_id: str | None = OWNER_ID,
    content: bytes | None = b"<html><body>ok</body></html>",
    content_type: str = "text/html",
) -> StoredVersionFile:
    payload = content if content is not None else b"blob-backed-bytes"
    return StoredVersionFile(
        user_id=user_id,
        sha256=hashlib.sha256(payload).hexdigest(),
        byte_len=len(payload),
        content_type=content_type,
        content=content,
        owner_id=owner_id,
    )


def _enable_local_dalton_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    monkeypatch.setenv("DALTON_ENABLED", "1")


# =============================================================================
# 1. Channel internal resolvers & POST /channels/internal/session/command
# =============================================================================


@pytest.mark.asyncio
async def test_channel_internal_resolvers_allow_empty_and_reject_blocking_phases(
    fake_ledger: FakeRemovalLedger,
) -> None:
    # Empty ledger: both resolvers succeed unchanged
    req_hdr = _make_request({"X-User-Id": OWNER_ID})
    assert await ch_router_mod._resolve_internal_user_id(req_hdr, None) == OWNER_ID
    assert await ch_router_mod._resolve_internal_user_id(_make_request(), OWNER_ID) == OWNER_ID
    assert await ch_router_mod._resolve_optional_internal_user_id(req_hdr) == OWNER_ID
    assert await ch_router_mod._resolve_optional_internal_user_id(_make_request()) is None

    # Blocking phases reject across both resolvers when the adopted identity is blocked
    for phase in BLOCKING_PHASES:
        fake_ledger.set_phase(OWNER_ID, phase)
        with pytest.raises(HTTPException) as exc1:
            await ch_router_mod._resolve_internal_user_id(_make_request(), OWNER_ID)
        assert exc1.value.status_code == 403

        with pytest.raises(HTTPException) as exc2:
            await ch_router_mod._resolve_internal_user_id(req_hdr, None)
        assert exc2.value.status_code == 403

        # Unused X-User-Id header does NOT block when body supplies an active user
        assert await ch_router_mod._resolve_internal_user_id(req_hdr, VIEWER_ID) == VIEWER_ID

        with pytest.raises(HTTPException) as exc4:
            await ch_router_mod._resolve_optional_internal_user_id(_make_request(), OWNER_ID)
        assert exc4.value.status_code == 403

        assert (
            await ch_router_mod._resolve_optional_internal_user_id(req_hdr, VIEWER_ID)
            == VIEWER_ID
        )

    # Company system user in unused X-User-Id header is still rejected
    req_company_hdr = _make_request({"X-User-Id": COMPANY_SYSTEM_USER_ID})
    with pytest.raises(HTTPException) as exc_company_req:
        await ch_router_mod._resolve_internal_user_id(req_company_hdr, VIEWER_ID)
    assert exc_company_req.value.status_code == 401
    with pytest.raises(HTTPException) as exc_company_opt:
        await ch_router_mod._resolve_optional_internal_user_id(req_company_hdr, VIEWER_ID)
    assert exc_company_opt.value.status_code == 401

    # A settled removal keeps the old UUID out
    for phase in SETTLED_PHASES:
        fake_ledger.set_phase(OWNER_ID, phase)
        with pytest.raises(HTTPException) as exc_settled:
            await ch_router_mod._resolve_internal_user_id(_make_request(), OWNER_ID)
        assert exc_settled.value.status_code == 403

    # Non-blocking phases allow again
    for phase in NON_BLOCKING_PHASES:
        fake_ledger.set_phase(OWNER_ID, phase)
        assert await ch_router_mod._resolve_internal_user_id(_make_request(), OWNER_ID) == OWNER_ID
        assert await ch_router_mod._resolve_optional_internal_user_id(req_hdr) == OWNER_ID

    # DB outage fails closed with 503
    fake_ledger.clear()
    fake_ledger.raise_error = RuntimeError("db down")
    with pytest.raises(HTTPException) as exc_db:
        await ch_router_mod._resolve_internal_user_id(_make_request(), OWNER_ID)
    assert exc_db.value.status_code == 503


@pytest.mark.asyncio
async def test_channel_internal_session_command_endpoint_blocks_removed_member(
    fake_ledger: FakeRemovalLedger,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", TEST_SERVICE_TOKEN)
    monkeypatch.setattr(
        ch_router_mod,
        "require_channel_platform_capability",
        create_autospec(ch_router_mod.require_channel_platform_capability, return_value=None),
    )
    exec_mock = create_autospec(
        ch_router_mod.execute_session_command,
        return_value={"ok": True, "cmd": "workspace_list", "workspaces": []},
    )
    monkeypatch.setattr(ch_router_mod, "execute_session_command", exec_mock)

    app = FastAPI()
    app.include_router(ch_router_mod.channels_router, prefix="/api/v1/dalton")
    # Bypass router-level capability dependency in unit test app
    from src.dalton import capabilities as cap_mod

    monkeypatch.setattr(
        cap_mod,
        "has_capability",
        create_autospec(cap_mod.has_capability, return_value=True),
    )

    body = {
        "cmd": "workspace_list",
        "platform": "feishu",
        "dalton_user_id": OWNER_ID,
        "scope_key": "feishu:dm:ou_test",
        "is_internal_query": True,
    }
    headers = {"X-Service-Token": TEST_SERVICE_TOKEN}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Empty ledger: succeeds
        ok_resp = await client.post(
            "/api/v1/dalton/channels/internal/session/command",
            json=body,
            headers=headers,
        )
        assert ok_resp.status_code == 200
        assert exec_mock.await_count == 1

        # Sealed / trashed / purging / transferring: rejected 403 before execute_session_command
        for phase in BLOCKING_PHASES:
            fake_ledger.set_phase(OWNER_ID, phase)
            denied_resp = await client.post(
                "/api/v1/dalton/channels/internal/session/command",
                json=body,
                headers=headers,
            )
            assert denied_resp.status_code == 403
        assert exec_mock.await_count == 1


@pytest.mark.asyncio
async def test_channel_session_command_platform_user_id_only_real_db_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real POST /channels/internal/session/command with ONLY platform_user_id (no dalton_user_id,
    no X-User-Id, and execute_session_command NOT mocked): channel_gateway resolves the binding
    from dalton_channel_identities and blocks on dalton_member_removals before reading workspaces."""
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", TEST_SERVICE_TOKEN)
    monkeypatch.setattr(
        ch_router_mod,
        "require_channel_platform_capability",
        create_autospec(ch_router_mod.require_channel_platform_capability, return_value=None),
    )
    from src.dalton import capabilities as cap_mod

    monkeypatch.setattr(
        cap_mod,
        "has_capability",
        create_autospec(cap_mod.has_capability, return_value=True),
    )
    monkeypatch.setattr(
        account_service,
        "read_standing",
        create_autospec(
            account_service.read_standing,
            return_value=SimpleNamespace(suspended=False),
        ),
    )
    monkeypatch.setattr(
        channel_gateway_db,
        "get_user_tier",
        create_autospec(channel_gateway_db.get_user_tier, return_value="internal"),
    )
    ws_list_mock = create_autospec(
        channel_gateway_db._get_writable_workspace_names,
        return_value={WORKSPACE_ID: "Alpha Research"},
    )
    monkeypatch.setattr(channel_gateway_db, "_get_writable_workspace_names", ws_list_mock)

    ledger_phases: dict[str, str] = {}
    now = datetime.now(timezone.utc)

    def _make_fake_conn() -> AsyncConnection[Any]:
        conn = create_autospec(AsyncConnection, instance=True)

        @asynccontextmanager
        async def _txn():
            yield None

        @asynccontextmanager
        async def _cursor(row_factory: Any = None):
            cur = create_autospec(AsyncCursor, instance=True)
            state: dict[str, Any] = {"row": None}

            async def _execute(sql: str, params: Any = None) -> None:
                norm = " ".join(str(sql).split())
                if "FROM dalton_channel_identities" in norm:
                    platform, puid = params
                    if platform == "feishu" and puid == "ou_feishu_member_1":
                        state["row"] = {
                            "user_id": OWNER_ID,
                            "platform": "feishu",
                            "platform_user_id": "ou_feishu_member_1",
                        }
                    else:
                        state["row"] = None
                elif "FROM dalton_member_removals" in norm:
                    uid = str(params[0])
                    phase = ledger_phases.get(uid)
                    if phase in member_removals_db.ACTIVE_BLOCKING_PHASE_SET:
                        state["row"] = {"phase": phase}
                    else:
                        state["row"] = None
                elif "FROM dalton_channel_session_generations" in norm:
                    state["row"] = None
                elif "SELECT NOW() AS db_now" in norm or "SELECT NOW()" in norm:
                    state["row"] = {"db_now": now, "now": now}
                else:
                    state["row"] = None

            async def _fetchone() -> Any:
                return state["row"]

            cur.execute.side_effect = _execute
            cur.fetchone.side_effect = _fetchone
            yield cur

        conn.transaction = _txn
        conn.cursor = _cursor
        return conn

    @asynccontextmanager
    async def _fake_get_db_connection(conn: Any = None):
        yield conn if conn is not None else _make_fake_conn()

    monkeypatch.setattr(channel_gateway_db, "get_db_connection", _fake_get_db_connection)
    monkeypatch.setattr(member_removals_db, "get_db_connection", _fake_get_db_connection)

    app = FastAPI()
    app.include_router(ch_router_mod.channels_router, prefix="/api/v1/dalton")

    # Gateway sends ONLY platform_user_id (no dalton_user_id, no X-User-Id)
    body = {
        "cmd": "workspace_list",
        "platform": "feishu",
        "platform_user_id": "ou_feishu_member_1",
        "scope_key": "feishu:dm:ou_feishu_member_1",
        "is_internal_query": True,
    }
    headers = {"X-Service-Token": TEST_SERVICE_TOKEN}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Empty ledger: binding resolves to OWNER_ID and returns workspace list
        ok_resp = await client.post(
            "/api/v1/dalton/channels/internal/session/command",
            json=body,
            headers=headers,
        )
        assert ok_resp.status_code == 200
        payload = ok_resp.json()
        assert payload["ok"] is True
        assert payload["dalton_user_id"] == OWNER_ID
        assert payload["workspaces"] == [
            {"workspace_id": WORKSPACE_ID, "name": "Alpha Research"}
        ]
        assert ws_list_mock.await_count == 1

        # Ledger blocking phases (while binding still exists): 403 before workspace read
        for phase in BLOCKING_PHASES:
            ledger_phases[OWNER_ID] = phase
            denied = await client.post(
                "/api/v1/dalton/channels/internal/session/command",
                json=body,
                headers=headers,
            )
            assert denied.status_code == 403
            assert "Alpha Research" not in denied.text
            assert WORKSPACE_ID not in denied.text
        assert ws_list_mock.await_count == 1


# =============================================================================
# 2. Public monitor files, candidate probe, realtime data, detail & permissions
# =============================================================================


@pytest.mark.asyncio
async def test_public_monitor_file_probe_detail_and_data_refuse_hidden_owners(
    fake_ledger: FakeRemovalLedger,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitor = _make_monitor(owner_user_id=OWNER_ID, visibility="public")
    stored = _make_stored_file(user_id=OWNER_ID, owner_id=OWNER_ID)
    now = datetime.now(timezone.utc)
    data_entry = MonitorDataEntry(
        monitor_id=MONITOR_ID,
        data_key="latest",
        payload={"price": 123.45},
        as_of=now,
        sha256="a" * 64,
        updated_at=now,
        attempt_seq=1,
        is_stale=False,
        last_error=None,
        last_attempt_at=now,
    )

    get_by_slug_mock = create_autospec(
        monitor_db.get_monitor_by_slug, return_value=monitor
    )
    monkeypatch.setattr(monitor_db, "get_monitor_by_slug", get_by_slug_mock)
    monkeypatch.setattr(
        monitor_db,
        "is_monitor_version_published",
        create_autospec(monitor_db.is_monitor_version_published, return_value=True),
    )
    monkeypatch.setattr(
        monitor_db,
        "get_monitor_data",
        create_autospec(monitor_db.get_monitor_data, return_value=data_entry),
    )
    monkeypatch.setattr(
        monitor_service,
        "_get_superseded_shared_document",
        create_autospec(monitor_service._get_superseded_shared_document, return_value=None),
    )
    monkeypatch.setattr(
        artifacts_db,
        "get_version_file",
        create_autospec(artifacts_db.get_version_file, return_value=stored),
    )
    monkeypatch.setattr(monitor_verify._CANDIDATE_PROBE_CODEC, "_key", b"p" * 32)
    probe_token = await monitor_verify.mint_candidate_probe_token(ARTIFACT_ID, 2)

    # Pre-removal (empty ledger): all public endpoints serve normally
    served = await monitor_service.serve_public_monitor_file("nvda-tracker", "2", "index.html")
    assert served.status == 200
    probed = await monitor_service.serve_public_monitor_file(
        "nvda-tracker", "2", "index.html", candidate_probe=probe_token
    )
    assert probed.status == 200
    detail = await monitor_service.get_public_monitor_detail("nvda-tracker")
    assert detail["monitor"]["slug"] == "nvda-tracker"
    probe_detail = await monitor_service.get_public_monitor_detail(
        "nvda-tracker", candidate_probe=probe_token
    )
    assert probe_detail["monitor"]["slug"] == "nvda-tracker"
    status_code, body, _ = await monitor_service.read_public_monitor_data("nvda-tracker", "latest")
    assert status_code == 200 and body is not None and body["data"] == {"price": 123.45}

    # Owner sealed / trashed / purging: pre-issued public file, probe, detail & data all 404
    for phase in HIDDEN_PHASES:
        fake_ledger.set_phase(OWNER_ID, phase)
        with pytest.raises(HTTPException) as exc_file:
            await monitor_service.serve_public_monitor_file("nvda-tracker", "2", "index.html")
        assert exc_file.value.status_code == 404

        with pytest.raises(HTTPException) as exc_probe:
            await monitor_service.serve_public_monitor_file(
                "nvda-tracker", "2", "index.html", candidate_probe=probe_token
            )
        assert exc_probe.value.status_code == 404

        with pytest.raises(HTTPException) as exc_detail:
            await monitor_service.get_public_monitor_detail("nvda-tracker")
        assert exc_detail.value.status_code == 404

        with pytest.raises(HTTPException) as exc_probe_detail:
            await monitor_service.get_public_monitor_detail(
                "nvda-tracker", candidate_probe=probe_token
            )
        assert exc_probe_detail.value.status_code == 404

        with pytest.raises(HTTPException) as exc_data:
            await monitor_service.read_public_monitor_data("nvda-tracker", "latest")
        assert exc_data.value.status_code == 404

    # Transferring (internal keep-data) and restored keep public monitors serving
    for phase in ("transferring", "restored"):
        fake_ledger.set_phase(OWNER_ID, phase)
        served_again = await monitor_service.serve_public_monitor_file(
            "nvda-tracker", "2", "index.html"
        )
        assert served_again.status == 200
        code_again, _, _ = await monitor_service.read_public_monitor_data("nvda-tracker", "latest")
        assert code_again == 200

    # Candidate probe with monitor is None still resolves workspace owner and refuses hidden owner
    get_by_slug_mock.return_value = None
    monkeypatch.setattr(
        artifacts_db,
        "artifact_workspace_id",
        create_autospec(artifacts_db.artifact_workspace_id, return_value=WORKSPACE_ID),
    )
    monkeypatch.setattr(
        monitor_service,
        "db_get_workspace",
        create_autospec(
            monitor_service.db_get_workspace,
            return_value={"workspace_id": WORKSPACE_ID, "user_id": OWNER_ID},
        ),
    )
    fake_ledger.set_phase(OWNER_ID, "sealed")
    with pytest.raises(HTTPException) as exc_null_mon:
        await monitor_service.serve_public_monitor_file(
            "nvda-tracker", "2", "index.html", candidate_probe=probe_token
        )
    assert exc_null_mon.value.status_code == 404


@pytest.mark.asyncio
async def test_monitor_permissions_and_preissued_grant_refuse_hidden_owner_and_revoked_viewer(
    fake_ledger: FakeRemovalLedger,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        monitor_perms,
        "get_user_tier",
        create_autospec(monitor_perms.get_user_tier, return_value="internal"),
    )
    public_mon = _make_monitor(owner_user_id=OWNER_ID, visibility="public")
    company_mon = _make_monitor(owner_user_id=OWNER_ID, visibility="company")
    company_sys_mon = _make_monitor(owner_user_id=COMPANY_SYSTEM_USER_ID, visibility="public")

    # Empty ledger: active viewer can view public and company monitors
    assert await monitor_perms.can_view_monitor(public_mon, VIEWER_ID) is True
    assert await monitor_perms.can_view_monitor(company_mon, VIEWER_ID) is True
    assert await monitor_perms.can_view_monitor(company_sys_mon, VIEWER_ID) is True

    # Owner in sealed / trashed / purging: public and company both denied
    for phase in HIDDEN_PHASES:
        fake_ledger.set_phase(OWNER_ID, phase)
        assert await monitor_perms.can_view_monitor(public_mon, VIEWER_ID) is False
        assert await monitor_perms.can_view_monitor(company_mon, VIEWER_ID) is False
    fake_ledger.set_phase(OWNER_ID, None)

    # Viewer in any blocking phase: denied even on active owner's public monitor
    for phase in BLOCKING_PHASES:
        fake_ledger.set_phase(VIEWER_ID, phase)
        assert await monitor_perms.can_view_monitor(public_mon, VIEWER_ID) is False
        assert await monitor_perms.can_view_monitor(company_sys_mon, VIEWER_ID) is False
    fake_ledger.set_phase(VIEWER_ID, None)

    # Pre-minted monitor_grant fails once owner is sealed/trashed or viewer is revoked
    monkeypatch.setattr(monitor_grants._MONITOR_CODEC, "_key", b"m" * 32)
    grant = await monitor_grants.mint_monitor_grant(MONITOR_ID, VIEWER_ID, acl_revision=1)
    monkeypatch.setattr(
        monitor_db,
        "get_monitor_by_id",
        create_autospec(monitor_db.get_monitor_by_id, return_value=public_mon),
    )
    monkeypatch.setattr(
        monitor_service,
        "_get_superseded_shared_document",
        create_autospec(monitor_service._get_superseded_shared_document, return_value=None),
    )
    monkeypatch.setattr(
        account_service,
        "read_standing",
        create_autospec(
            account_service.read_standing,
            return_value=SimpleNamespace(suspended=False),
        ),
    )
    mon_ok, uid_ok = await monitor_service._authorize_grant(grant.token)
    assert mon_ok.monitor_id == MONITOR_ID and uid_ok == VIEWER_ID

    fake_ledger.set_phase(OWNER_ID, "trashed")
    with pytest.raises(HTTPException) as exc_owner:
        await monitor_service._authorize_grant(grant.token)
    assert exc_owner.value.status_code == 403

    fake_ledger.set_phase(OWNER_ID, None)
    fake_ledger.set_phase(VIEWER_ID, "sealed")
    with pytest.raises(HTTPException) as exc_viewer:
        await monitor_service._authorize_grant(grant.token)
    assert exc_viewer.value.status_code == 403


# =============================================================================
# 3. Shared documents: can_view, unshared link auth, pre-minted grant
# =============================================================================


@pytest.mark.asyncio
async def test_shared_documents_refuse_hidden_owner_and_revoked_viewer(
    fake_ledger: FakeRemovalLedger,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setattr(
        shared_docs,
        "get_user_tier",
        create_autospec(shared_docs.get_user_tier, return_value="internal"),
    )
    public_doc = _make_shared_doc(owner_user_id=OWNER_ID, visibility="public")
    company_doc = _make_shared_doc(owner_user_id=OWNER_ID, visibility="company")
    monkeypatch.setattr(
        shared_docs,
        "_find_record_or_legacy_monitor",
        create_autospec(
            shared_docs._find_record_or_legacy_monitor,
            return_value=(company_doc, False),
        ),
    )

    # Empty ledger: public/company viewable; unshared link prompts 401 for anonymous & admits colleague
    assert await shared_docs.can_view_shared_document(public_doc, VIEWER_ID) is True
    assert await shared_docs.can_view_shared_document(company_doc, VIEWER_ID) is True
    with pytest.raises(HTTPException) as exc_signin:
        await shared_docs.authorize_unshared_link_via_dalton_document(
            ARTIFACT_ID, None, path="reports/memo.md"
        )
    assert exc_signin.value.status_code == 401
    assert (
        await shared_docs.authorize_unshared_link_via_dalton_document(
            ARTIFACT_ID, VIEWER_ID, path="reports/memo.md"
        )
        is True
    )

    # Owner in sealed / trashed / purging: public & company denied; anonymous gets False (no 401 leak)
    for phase in HIDDEN_PHASES:
        fake_ledger.set_phase(OWNER_ID, phase)
        assert await shared_docs.can_view_shared_document(public_doc, VIEWER_ID) is False
        assert await shared_docs.can_view_shared_document(company_doc, VIEWER_ID) is False
        assert (
            await shared_docs.authorize_unshared_link_via_dalton_document(
                ARTIFACT_ID, None, path="reports/memo.md"
            )
            is False
        )
        assert (
            await shared_docs.authorize_unshared_link_via_dalton_document(
                ARTIFACT_ID, VIEWER_ID, path="reports/memo.md"
            )
            is False
        )

    # Pre-minted shared document grant refused after owner sealed or viewer revoked
    fake_ledger.clear()
    monkeypatch.setattr(monitor_grants._SHARED_DOC_CODEC, "_key", b"d" * 32)
    doc_grant = await monitor_grants.mint_shared_document_grant(
        ARTIFACT_ID, VIEWER_ID, acl_revision=1
    )
    monkeypatch.setattr(
        account_service,
        "read_standing",
        create_autospec(
            account_service.read_standing,
            return_value=SimpleNamespace(suspended=False),
        ),
    )
    monkeypatch.setattr(
        artifacts_db,
        "get_version_file",
        create_autospec(
            artifacts_db.get_version_file,
            return_value=_make_stored_file(
                user_id=OWNER_ID,
                owner_id=OWNER_ID,
                content=b"# Memo",
                content_type="text/markdown",
            ),
        ),
    )
    ok_file = await shared_docs.serve_shared_document_file(doc_grant.token, "1", "reports/memo.md")
    assert ok_file.status == 200

    fake_ledger.set_phase(OWNER_ID, "sealed")
    with pytest.raises(HTTPException) as exc_doc_owner:
        await shared_docs.serve_shared_document_file(doc_grant.token, "1", "reports/memo.md")
    assert exc_doc_owner.value.status_code == 403

    fake_ledger.set_phase(OWNER_ID, None)
    fake_ledger.set_phase(VIEWER_ID, "trashed")
    with pytest.raises(HTTPException) as exc_doc_viewer:
        await shared_docs.serve_shared_document_file(doc_grant.token, "1", "reports/memo.md")
    assert exc_doc_viewer.value.status_code == 403


# =============================================================================
# 4. serves_public_links & organization sharing admits_member
# =============================================================================


@pytest.mark.asyncio
async def test_serves_public_links_closes_for_hidden_owner_and_fails_closed(
    fake_ledger: FakeRemovalLedger,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_local_dalton_auth(monkeypatch)
    allow_all = merge_policy(None, None)
    assert allow_all.allows(PUBLIC_LINKS)
    monkeypatch.setattr(
        account_service,
        "policy_for",
        create_autospec(account_service.policy_for, return_value=allow_all),
    )

    # Empty ledger: unchanged (True)
    assert await account_service.serves_public_links(OWNER_ID) is True

    # Every phase of a removal in progress or done closes them (4b-2), transferring included
    for phase in (*HIDDEN_PHASES, "transferring"):
        fake_ledger.set_phase(OWNER_ID, phase)
        assert await account_service.serves_public_links(OWNER_ID) is False

    # restored: links serve again
    fake_ledger.set_phase(OWNER_ID, "restored")
    assert await account_service.serves_public_links(OWNER_ID) is True

    # DB outage fails closed (False)
    fake_ledger.clear()
    fake_ledger.raise_error = RuntimeError("ledger unavailable")
    assert await account_service.serves_public_links(OWNER_ID) is False

    # Platform mode with teams disabled + DALTON_ENABLED=1 STILL checks removal ledger
    fake_ledger.clear()
    monkeypatch.setattr(app_settings, "HOST_MODE", "platform")
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setattr(
        account_service.membership,
        "teams_door_open",
        create_autospec(account_service.membership.teams_door_open, return_value=False),
    )
    assert await account_service.serves_public_links(OWNER_ID) is True
    for phase in HIDDEN_PHASES:
        fake_ledger.set_phase(OWNER_ID, phase)
        assert await account_service.serves_public_links(OWNER_ID) is False


@pytest.mark.asyncio
async def test_admits_member_blocks_viewer_and_owner_on_both_dalton_and_platform_branches(
    fake_ledger: FakeRemovalLedger,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # --- Branch A: Dalton 5s cache branch (teams_door_open() == False) ---
    _enable_local_dalton_auth(monkeypatch)
    teams_door_mock = create_autospec(share_audience.teams_door_open, return_value=False)
    monkeypatch.setattr(share_audience, "teams_door_open", teams_door_mock)
    # Even if the 5s role cache still says both are internal/admin, the removal ledger wins
    monkeypatch.setattr(
        access_tiers_mod,
        "is_internal_or_admin",
        create_autospec(access_tiers_mod.is_internal_or_admin, return_value=True),
    )

    assert await share_audience.admits_member(VIEWER_ID, OWNER_ID) is True

    for phase in BLOCKING_PHASES:
        fake_ledger.set_phase(VIEWER_ID, phase)
        assert await share_audience.admits_member(VIEWER_ID, OWNER_ID) is False
    fake_ledger.set_phase(VIEWER_ID, None)

    for phase in BLOCKING_PHASES:
        fake_ledger.set_phase(OWNER_ID, phase)
        assert await share_audience.admits_member(VIEWER_ID, OWNER_ID) is False
    fake_ledger.set_phase(OWNER_ID, None)

    # DB outage raises AccountUnknown (503)
    fake_ledger.raise_error = RuntimeError("db down")
    with pytest.raises(account_service.AccountUnknown):
        await share_audience.admits_member(VIEWER_ID, OWNER_ID)
    fake_ledger.clear()

    # --- Branch B: Platform member branch (teams_door_open() == True) ---
    monkeypatch.setattr(app_settings, "HOST_MODE", "platform")
    monkeypatch.setenv("DALTON_ENABLED", "1")
    teams_door_mock.return_value = True
    org = Org(id="org-1", name="Acme", suspended=False)
    monkeypatch.setattr(
        share_audience,
        "member_of",
        create_autospec(share_audience.member_of, return_value=org),
    )
    monkeypatch.setattr(
        share_audience,
        "active_in",
        create_autospec(share_audience.active_in, return_value=True),
    )

    assert await share_audience.admits_member(VIEWER_ID, OWNER_ID) is True

    fake_ledger.set_phase(VIEWER_ID, "sealed")
    assert await share_audience.admits_member(VIEWER_ID, OWNER_ID) is False
    fake_ledger.set_phase(VIEWER_ID, None)

    fake_ledger.set_phase(OWNER_ID, "trashed")
    assert await share_audience.admits_member(VIEWER_ID, OWNER_ID) is False


# =============================================================================
# 5. Artifact preview proxy (workspace owner gate + file row blob owner read)
# =============================================================================


@pytest.mark.asyncio
async def test_artifact_proxy_owner_grant_gates_by_workspace_owner_and_reads_blob_by_file_user(
    fake_ledger: FakeRemovalLedger,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Verify get_version_file SQL selects w.user_id AS owner_id in a single query
    captured_sql: list[str] = []

    @asynccontextmanager
    async def _capture_conn(conn: Any = None):
        fake_conn = create_autospec(AsyncConnection, instance=True)

        @asynccontextmanager
        async def _cursor(row_factory: Any = None):
            cur = create_autospec(AsyncCursor, instance=True)

            async def _execute(sql: str, params: Any = None) -> None:
                captured_sql.append(" ".join(str(sql).split()))

            cur.execute.side_effect = _execute
            cur.fetchone.return_value = {
                "user_id": OWNER_ID,
                "owner_id": ADMIN_ID,
                "sha256": "a" * 64,
                "byte_len": 4,
                "content_type": "text/plain",
                "content": b"test",
            }
            yield cur

        fake_conn.cursor = _cursor
        yield fake_conn

    monkeypatch.setattr(artifact_versions_db, "get_db_connection", _capture_conn)
    fetched_vfile = await artifact_versions_db.get_version_file(ARTIFACT_ID, 1, "report.txt")
    assert fetched_vfile is not None
    assert fetched_vfile.user_id == OWNER_ID
    assert fetched_vfile.owner_id == ADMIN_ID
    assert any("w.user_id AS owner_id" in sql for sql in captured_sql)

    # Gate applies whenever DALTON_ENABLED=1, including HOST_MODE=platform (no extra workspace queries)
    monkeypatch.setattr(app_settings, "HOST_MODE", "platform")
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setattr(artifact_grants._OWNER, "_key", b"o" * 32)
    monkeypatch.setattr(
        account_service,
        "read_standing",
        create_autospec(
            account_service.read_standing,
            return_value=SimpleNamespace(suspended=False),
        ),
    )

    blob_bytes = b"transferred-artifact-payload"
    current_stored = {
        "file": _make_stored_file(
            user_id=OWNER_ID,  # file row keeps original creator's blob namespace
            owner_id=OWNER_ID,  # current workspaces.user_id returned by get_version_file
            content=None,
            content_type="text/plain",
        )
    }

    monkeypatch.setattr(
        proxy_artifacts,
        "get_version_file",
        create_autospec(
            proxy_artifacts.get_version_file,
            side_effect=lambda *_a, **_kw: current_stored["file"],
        ),
    )
    ws_id_spy = create_autospec(proxy_artifacts.artifact_workspace_id)
    ws_get_spy = create_autospec(proxy_artifacts.get_workspace)
    monkeypatch.setattr(proxy_artifacts, "artifact_workspace_id", ws_id_spy)
    monkeypatch.setattr(proxy_artifacts, "get_workspace", ws_get_spy)
    fetch_blob_mock = create_autospec(proxy_artifacts.fetch_blob, return_value=blob_bytes)
    monkeypatch.setattr(proxy_artifacts, "fetch_blob", fetch_blob_mock)

    # Pre-issued owner grant
    owner_grant = await artifact_grants.mint_artifact_grant(ARTIFACT_ID)

    # Empty ledger: serves 200 and reads blob with stored.user_id without extra workspace queries
    served = await proxy_artifacts.load_artifact_file(owner_grant.token, "1", "report.txt")
    assert served is not None and served.status == 200 and served.body == blob_bytes
    fetch_blob_mock.assert_awaited_once_with(OWNER_ID, current_stored["file"].sha256)
    ws_id_spy.assert_not_called()
    ws_get_spy.assert_not_called()

    # Workspace owner sealed / trashed / purging / transferring: refused (None -> 404) even in platform mode
    for phase in BLOCKING_PHASES:
        fake_ledger.set_phase(OWNER_ID, phase)
        assert await proxy_artifacts.load_artifact_file(owner_grant.token, "1", "report.txt") is None
    ws_id_spy.assert_not_called()
    ws_get_spy.assert_not_called()

    # After transfer_to_admin: workspace w.user_id becomes ADMIN_ID while stored.user_id stays OWNER_ID.
    # Even if OWNER_ID is still blocked, gate checks stored.owner_id (ADMIN_ID) and reads blob via stored.user_id (OWNER_ID)!
    current_stored["file"] = _make_stored_file(
        user_id=OWNER_ID,
        owner_id=ADMIN_ID,
        content=None,
        content_type="text/plain",
    )
    fetch_blob_mock.reset_mock()
    served_after_transfer = await proxy_artifacts.load_artifact_file(
        owner_grant.token, "1", "report.txt"
    )
    assert (
        served_after_transfer is not None
        and served_after_transfer.status == 200
        and served_after_transfer.body == blob_bytes
    )
    fetch_blob_mock.assert_awaited_once_with(OWNER_ID, current_stored["file"].sha256)

    # DB outage checking ledger -> ArtifactFileUnavailable (503)
    fake_ledger.clear()
    fake_ledger.raise_error = RuntimeError("ledger db error")
    with pytest.raises(proxy_artifacts.ArtifactFileUnavailable):
        await proxy_artifacts.load_artifact_file(owner_grant.token, "1", "report.txt")


@pytest.mark.asyncio
async def test_artifact_proxy_workspace_member_visitor_and_member_grants_enforce_ledger(
    fake_ledger: FakeRemovalLedger,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_local_dalton_auth(monkeypatch)
    monkeypatch.setattr(artifact_grants._MEMBER, "_key", b"w" * 32)
    monkeypatch.setattr(artifact_grants._VISITOR, "_key", b"s" * 32)
    monkeypatch.setattr(_MEMBER_GRANT_CODEC, "_key", b"f" * 32)
    teams_door_mock = create_autospec(share_audience.teams_door_open, return_value=False)
    monkeypatch.setattr(share_audience, "teams_door_open", teams_door_mock)
    monkeypatch.setattr(
        access_tiers_mod,
        "is_internal_or_admin",
        create_autospec(access_tiers_mod.is_internal_or_admin, return_value=True),
    )
    monkeypatch.setattr(
        account_service,
        "policy_for",
        create_autospec(account_service.policy_for, return_value=merge_policy(None, None)),
    )

    # --- 1. Workspace member grant (_workspace_member_file) ---
    ws_member_grant = await artifact_grants.mint_artifact_member_grant(ARTIFACT_ID, VIEWER_ID)
    ws_row = {"workspace_id": WORKSPACE_ID, "user_id": SHARED_HOLDER_ID}
    stored_ws = _make_stored_file(user_id=OWNER_ID, owner_id=None, content=b"ws-data", content_type="text/plain")
    monkeypatch.setattr(
        proxy_artifacts,
        "artifact_workspace_id",
        create_autospec(proxy_artifacts.artifact_workspace_id, return_value=WORKSPACE_ID),
    )
    monkeypatch.setattr(
        proxy_artifacts,
        "get_workspace",
        create_autospec(proxy_artifacts.get_workspace, side_effect=lambda _wid: dict(ws_row)),
    )
    monkeypatch.setattr(
        proxy_artifacts,
        "workspace_access",
        create_autospec(
            proxy_artifacts.workspace_access,
            return_value=Access(SHARED_HOLDER_ID, SimpleNamespace()),
        ),
    )
    monkeypatch.setattr(
        proxy_artifacts,
        "get_version_file",
        create_autospec(proxy_artifacts.get_version_file, return_value=stored_ws),
    )

    ok_ws = await proxy_artifacts.load_artifact_file(ws_member_grant.token, "1", "data.txt")
    assert ok_ws is not None and ok_ws.status == 200

    fake_ledger.set_phase(VIEWER_ID, "trashed")
    assert await proxy_artifacts.load_artifact_file(ws_member_grant.token, "1", "data.txt") is None
    fake_ledger.set_phase(VIEWER_ID, None)

    # Personal workspace owner in blocking phase also denied
    ws_row["user_id"] = OWNER_ID
    fake_ledger.set_phase(OWNER_ID, "sealed")
    assert await proxy_artifacts.load_artifact_file(ws_member_grant.token, "1", "data.txt") is None
    fake_ledger.clear()

    # --- 2. Visitor public share grant (_visitor_file) & org member grant (_member_file) ---
    visitor_grant = await artifact_grants.mint_artifact_share_grant(
        "sharecode123", ARTIFACT_ID, revision=1, seq=1
    )
    file_member_grant = await mint_file_grant(
        "sharecode123", ARTIFACT_ID, revision=1, seq=1, viewer_id=VIEWER_ID
    )
    blob_bytes = b"shared-blob-data"
    shared_stored = _make_stored_file(
        user_id=OWNER_ID,
        owner_id=OWNER_ID,
        content=None,
        content_type="text/plain",
    )
    current_shared = {"stored": shared_stored}
    monkeypatch.setattr(
        proxy_artifacts,
        "get_shared_version_file",
        create_autospec(
            proxy_artifacts.get_shared_version_file,
            side_effect=lambda **kwargs: current_shared["stored"],
        ),
    )
    fetch_blob_mock = create_autospec(proxy_artifacts.fetch_blob, return_value=blob_bytes)
    monkeypatch.setattr(proxy_artifacts, "fetch_blob", fetch_blob_mock)

    assert (await proxy_artifacts.load_artifact_file(visitor_grant.token, "1", "a.txt")) is not None
    assert (await proxy_artifacts.load_artifact_file(file_member_grant.token, "1", "a.txt")) is not None

    # Owner sealed / trashed: both visitor and org-member grants refuse
    for phase in ("sealed", "trashed"):
        fake_ledger.set_phase(OWNER_ID, phase)
        assert await proxy_artifacts.load_artifact_file(visitor_grant.token, "1", "a.txt") is None
        assert await proxy_artifacts.load_artifact_file(file_member_grant.token, "1", "a.txt") is None

    # Transferred workspace: owner_id becomes ADMIN_ID while stored.user_id stays OWNER_ID
    current_shared["stored"] = _make_stored_file(
        user_id=OWNER_ID,
        owner_id=ADMIN_ID,
        content=None,
        content_type="text/plain",
    )
    fetch_blob_mock.reset_mock()
    served_org = await proxy_artifacts.load_artifact_file(file_member_grant.token, "1", "a.txt")
    assert served_org is not None and served_org.body == blob_bytes
    fetch_blob_mock.assert_awaited_once_with(OWNER_ID, current_shared["stored"].sha256)

    # Revoked viewer cannot use pre-minted org-member grant
    fake_ledger.set_phase(VIEWER_ID, "sealed")
    assert await proxy_artifacts.load_artifact_file(file_member_grant.token, "1", "a.txt") is None


# =============================================================================
# 6. Chat uploads sandbox relay (real owner from upload row + workspace)
# =============================================================================


@pytest.mark.asyncio
async def test_chat_upload_sandbox_relay_gates_by_real_workspace_owner(
    fake_ledger: FakeRemovalLedger,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Verify db_chat_uploads.get_upload joins workspaces to return workspace_owner_user_id in one query
    upload_sql: list[str] = []

    @asynccontextmanager
    async def _capture_upload_conn(conn: Any = None):
        fake_conn = create_autospec(AsyncConnection, instance=True)

        @asynccontextmanager
        async def _cursor(row_factory: Any = None):
            cur = create_autospec(AsyncCursor, instance=True)

            async def _execute(sql: str, params: Any = None) -> None:
                upload_sql.append(" ".join(str(sql).split()))

            cur.execute.side_effect = _execute
            cur.fetchone.return_value = {
                "upload_id": "up-1",
                "user_id": OWNER_ID,
                "workspace_id": WORKSPACE_ID,
                "workspace_owner_user_id": ADMIN_ID,
            }
            yield cur

        fake_conn.cursor = _cursor
        yield fake_conn

    monkeypatch.setattr(db_chat_uploads, "get_db_connection", _capture_upload_conn)
    joined_row = await db_chat_uploads.get_upload("up-1")
    assert joined_row is not None and joined_row["workspace_owner_user_id"] == ADMIN_ID
    assert any(
        "LEFT JOIN workspaces w" in sql and "w.user_id AS workspace_owner_user_id" in sql
        for sql in upload_sql
    )

    monkeypatch.setenv("APP_ENV", "core")
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.setenv(
        "DALTON_CHAT_UPLOAD_SIGNING_SECRET", "step1b-relay-secret-0123456789abcdef"
    )
    get_dalton_config.cache_clear()

    payload = b"chat-upload-relay-payload-bytes"
    sha_hex = hashlib.sha256(payload).hexdigest()
    upload_id = str(uuid.uuid4())
    object_key = f"private-media/chat-uploads/{WORKSPACE_ID}/{upload_id}/model.xlsx"
    upload_row: dict[str, Any] = {
        "upload_id": upload_id,
        "user_id": OWNER_ID,
        "workspace_id": WORKSPACE_ID,
        "workspace_owner_user_id": OWNER_ID,
        "object_key": object_key,
        "size_bytes": len(payload),
        "actual_sha256": sha_hex,
        "state": "ready",
        "cleaned_at": None,
        "filename": "model.xlsx",
        "mime_type": "application/octet-stream",
    }

    monkeypatch.setattr(
        chat_storage,
        "is_chat_upload_storage_configured",
        create_autospec(chat_storage.is_chat_upload_storage_configured, return_value=True),
    )
    monkeypatch.setattr(
        db_chat_uploads,
        "get_upload",
        create_autospec(db_chat_uploads.get_upload, side_effect=lambda _uid: dict(upload_row)),
    )
    monkeypatch.setattr(
        db_chat_uploads,
        "is_upload_retained_for_recovery",
        create_autospec(db_chat_uploads.is_upload_retained_for_recovery, return_value=True),
    )
    ws_perm_spy = create_autospec(db_chat_uploads.get_workspace_permission_row)
    monkeypatch.setattr(db_chat_uploads, "get_workspace_permission_row", ws_perm_spy)
    monkeypatch.setattr(
        chat_storage,
        "iter_stored_object_chunks",
        create_autospec(
            chat_storage.iter_stored_object_chunks,
            side_effect=lambda _k, chunk_size=4 * 1024 * 1024: iter([payload]),
        ),
    )

    # Pre-issued sandbox relay token
    token, _ = chat_uploads_svc.mint_sandbox_object_token(
        upload_id=upload_id,
        workspace_id=WORKSPACE_ID,
        object_key=object_key,
        size_bytes=len(payload),
        sha256_hex=sha_hex,
        now_ts=int(time.time()),
    )

    # 1. Empty ledger: streams verified bytes without extra workspace query
    _, stream = await chat_uploads_svc.prepare_sandbox_object_download(token)
    chunks = [chunk async for chunk in stream]
    assert b"".join(chunks) == payload
    ws_perm_spy.assert_not_called()

    # 2. Personal workspace owner in sealed / trashed / purging / transferring: 403
    for phase in BLOCKING_PHASES:
        fake_ledger.set_phase(OWNER_ID, phase)
        with pytest.raises(HTTPException) as exc:
            await chat_uploads_svc.prepare_sandbox_object_download(token)
        assert exc.value.status_code == 403
    ws_perm_spy.assert_not_called()

    # 3. Transferred workspace: workspace_owner_user_id is ADMIN_ID (active) -> allowed even if row["user_id"] is OWNER_ID
    upload_row["workspace_owner_user_id"] = ADMIN_ID
    _, stream_transferred = await chat_uploads_svc.prepare_sandbox_object_download(token)
    assert b"".join([c async for c in stream_transferred]) == payload

    # 4. Shared workspace: workspace_owner_user_id is shared holder -> allowed for colleagues
    upload_row["workspace_owner_user_id"] = SHARED_HOLDER_ID
    _, stream_shared = await chat_uploads_svc.prepare_sandbox_object_download(token)
    assert b"".join([c async for c in stream_shared]) == payload

    # 5. Missing workspace (LEFT JOIN NULL) falls back to row["user_id"] -> 403 when uploader is blocked
    upload_row["workspace_owner_user_id"] = None
    with pytest.raises(HTTPException) as exc_fallback:
        await chat_uploads_svc.prepare_sandbox_object_download(token)
    assert exc_fallback.value.status_code == 403

    # 6. Ledger query failure -> fail-closed 503
    fake_ledger.clear()
    fake_ledger.raise_error = RuntimeError("ledger db failed")
    with pytest.raises(HTTPException) as exc_ledger_err:
        await chat_uploads_svc.prepare_sandbox_object_download(token)
    assert exc_ledger_err.value.status_code == 503
    ws_perm_spy.assert_not_called()


# =============================================================================
# 7. Automation scheduler claim_due_automations skips users in removal ledger
# =============================================================================


class _FakeAutomationClaimDB:
    """In-memory DB evaluating ``claim_due_automations`` SQL including ``NOT EXISTS`` ledger filter."""

    def __init__(self, automations: list[dict[str, Any]], removals: dict[str, str]) -> None:
        self.automations = automations
        self.removals = removals
        self.executed_sql: list[str] = []
        self.inserted_executions: list[str] = []

    def make_conn(self) -> AsyncConnection[Any]:
        db = self
        conn = create_autospec(AsyncConnection, instance=True)

        @asynccontextmanager
        async def _txn():
            yield None

        @asynccontextmanager
        async def _cursor(row_factory: Any = None):
            cur = create_autospec(AsyncCursor, instance=True)
            state: dict[str, Any] = {"rows": []}

            async def _execute(sql: str, params: Any = None) -> None:
                norm = " ".join(str(sql).split())
                db.executed_sql.append(norm)
                if norm.startswith("SELECT") and "FROM automations" in norm:
                    now_val, limit_val = params
                    filter_removals = "dalton_member_removals" in norm
                    matched: list[dict[str, Any]] = []
                    for row in db.automations:
                        if (
                            row["status"] != "active"
                            or row.get("deleted_at") is not None
                            or row["trigger_type"] == "price"
                            or row["next_run_at"] is None
                            or row["next_run_at"] > now_val
                        ):
                            continue
                        if filter_removals:
                            phase = db.removals.get(row["user_id"])
                            if phase in member_removals_db.ACTIVE_BLOCKING_PHASE_SET:
                                continue
                        matched.append(dict(row))
                    matched.sort(key=lambda r: r["next_run_at"])
                    state["rows"] = matched[: int(limit_val)]
                elif norm.startswith("UPDATE automations"):
                    aid = str(params[-1])
                    for row in db.automations:
                        if str(row["automation_id"]) == aid:
                            row["next_run_at"] = None
                            row["last_run_at"] = datetime.now(timezone.utc)
                    state["rows"] = []
                elif norm.startswith("INSERT INTO automation_executions"):
                    db.inserted_executions.append(str(params[1]))
                    state["rows"] = []
                else:
                    state["rows"] = []

            async def _fetchall() -> list[dict[str, Any]]:
                return list(state["rows"])

            cur.execute.side_effect = _execute
            cur.fetchall.side_effect = _fetchall
            yield cur

        conn.transaction = _txn
        conn.cursor = _cursor
        return conn


@pytest.mark.asyncio
async def test_claim_due_automations_skips_ledger_users_and_preserves_empty_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setattr(
        backend_drain,
        "is_draining_in_txn",
        create_autospec(backend_drain.is_draining_in_txn, return_value=False),
    )

    now = datetime.now(timezone.utc)
    past = now - timedelta(minutes=5)

    def _auto_row(uid: str, name: str) -> dict[str, Any]:
        return {
            "automation_id": str(uuid.uuid4()),
            "user_id": uid,
            "name": name,
            "description": None,
            "trigger_type": "cron",
            "cron_expression": "0 9 * * *",
            "timezone": "UTC",
            "trigger_config": {},
            "next_run_at": past,
            "last_run_at": None,
            "agent_mode": "ptc",
            "instruction": "run",
            "workspace_id": WORKSPACE_ID,
            "llm_model": None,
            "additional_context": None,
            "thread_strategy": "new",
            "conversation_thread_id": None,
            "status": "active",
            "max_failures": 3,
            "failure_count": 0,
            "metadata": {},
            "file_name": f"{name}.md",
            "delivery_config": None,
            "created_at": past,
            "updated_at": past,
            "scope": "company" if uid == COMPANY_SYSTEM_USER_ID else "personal",
            "deleted_at": None,
        }

    # Case 1: Empty ledger -> claims every due automation unchanged
    empty_rows = [_auto_row(OWNER_ID, "owner-job"), _auto_row(VIEWER_ID, "viewer-job")]
    fake_empty = _FakeAutomationClaimDB(empty_rows, removals={})

    @asynccontextmanager
    async def _get_conn_empty(conn: Any = None):
        yield fake_empty.make_conn()

    monkeypatch.setattr(auto_db, "get_db_connection", _get_conn_empty)
    claimed_empty = await auto_db.claim_due_automations(now, "srv-1", limit=10)
    assert {r["user_id"] for r in claimed_empty} == {OWNER_ID, VIEWER_ID}
    assert any("NOT EXISTS" in sql and "dalton_member_removals" in sql for sql in fake_empty.executed_sql)

    # Case 2: Users in sealed / trashed / purging / transferring are skipped;
    # active, restored, and company system automations are claimed
    sealed_u = "u-sealed"
    trashed_u = "u-trashed"
    purging_u = "u-purging"
    transferring_u = "u-transferring"
    restored_u = "u-restored"

    mixed_rows = [
        _auto_row(sealed_u, "sealed-job"),
        _auto_row(trashed_u, "trashed-job"),
        _auto_row(purging_u, "purging-job"),
        _auto_row(transferring_u, "transferring-job"),
        _auto_row(restored_u, "restored-job"),
        _auto_row(ADMIN_ID, "admin-job"),
        _auto_row(COMPANY_SYSTEM_USER_ID, "company-job"),
    ]
    fake_mixed = _FakeAutomationClaimDB(
        mixed_rows,
        removals={
            sealed_u: "sealed",
            trashed_u: "trashed",
            purging_u: "purging",
            transferring_u: "transferring",
            restored_u: "restored",
        },
    )

    @asynccontextmanager
    async def _get_conn_mixed(conn: Any = None):
        yield fake_mixed.make_conn()

    monkeypatch.setattr(auto_db, "get_db_connection", _get_conn_mixed)
    claimed_mixed = await auto_db.claim_due_automations(now, "srv-1", limit=10)
    assert {r["user_id"] for r in claimed_mixed} == {
        restored_u,
        ADMIN_ID,
        COMPANY_SYSTEM_USER_ID,
    }
    # Skipped users' automations remain untouched (next_run_at not cleared)
    by_user = {r["user_id"]: r for r in mixed_rows}
    for blocked_uid in (sealed_u, trashed_u, purging_u, transferring_u):
        assert by_user[blocked_uid]["next_run_at"] == past


@pytest.mark.asyncio
async def test_any_user_access_revoked_shared_helper_semantics(
    fake_ledger: FakeRemovalLedger,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    # Empty / blank IDs are skipped without querying the ledger
    assert await removal_state.any_user_access_revoked(None, "", "   ") is False

    # Active users pass
    assert await removal_state.any_user_access_revoked(VIEWER_ID, OWNER_ID) is False

    # First revoked user returns True and emits optional refusal_log
    fake_ledger.set_phase(OWNER_ID, "sealed")
    with caplog.at_level(logging.INFO, logger=removal_state.logger.name):
        assert (
            await removal_state.any_user_access_revoked(
                VIEWER_ID,
                OWNER_ID,
                refusal_log="Refusing request: owner in removal ledger",
            )
            is True
        )
    assert any("Refusing request: owner in removal ledger" in r.message for r in caplog.records)

    # DB outage without on_error fails closed (returns True) and logs a warning
    fake_ledger.clear()
    fake_ledger.raise_error = RuntimeError("db down")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=removal_state.logger.name):
        assert (
            await removal_state.any_user_access_revoked(
                OWNER_ID, context="serves_public_links owner_id=u-1"
            )
            is True
        )
    assert any("serves_public_links owner_id=u-1" in r.message for r in caplog.records)

    # DB outage with on_error raises the mapped exception chained from the cause
    class _CustomUnavailable(Exception):
        pass

    with pytest.raises(_CustomUnavailable, match="member removal state unreadable: db down") as exc_info:
        await removal_state.any_user_access_revoked(OWNER_ID, on_error=_CustomUnavailable)
    assert isinstance(exc_info.value.__cause__, RuntimeError)
