"""Unit tests for Channel Phase 2 Batch 4 Step 2 (Backend):
- Migration d069_channel_context_menu_drafts (single head, offline SQL upgrade/downgrade)
- Settings switch DALTON_CHANNEL_CONTEXT_MENU_ENABLED + YAML configs
- Capability gating for /internal/context-menu/prepare & /consume
- prepare_discord_context_menu_draft (GuildText / PublicThread allow_public_thread,
  Announcement / PrivateThread / Forum / DM -> False, unlinked / external veto)
- consume_discord_context_menu_draft (atomic ctx: inbound insert, multi-click on same
  source message, double-consume / expired / clicker-mismatch rollback, lost-write
  workspace fallback to Home)
- I-1 replay & recover_channel_state for ctx: rows (conversation_responses backfill
  before 30-minute expiry, 30m pending -> failed, expired draft cleanup)
"""

from __future__ import annotations

import ast
from contextlib import asynccontextmanager
import copy
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import subprocess
import sys
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid5

from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from src.dalton.app.channels_router import channels_router
from src.dalton.capabilities import (
    DALTON_ROUTE_CAPABILITY_REGISTRY,
    CapabilityId,
)
from src.dalton.database import channel_gateway as cg_db
from src.dalton.database import weixin_multi_account as wx_db
from src.dalton.settings import is_channel_context_menu_enabled
from src.server.database.home_workspace import get_home_workspace_id

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATION_D069_PATH = (
    REPO_ROOT / "src" / "dalton" / "migrations" / "versions" / "d069_channel_context_menu_drafts.py"
)

USER_ALICE = "user_alice_ctx"
USER_EXT = "user_ext_ctx"
DISCORD_ALICE = "444444444444444444"
DISCORD_BOB = "555555555555555555"
DISCORD_EXT = "666666666666666666"
GUILD_ID = "111111111111111111"
TEXT_CH_ID = "222222222222222222"
UNBOUND_CH_ID = "222222222222222299"
PUBLIC_THREAD_ID = "333333333333333333"
ANNOUNCE_CH_ID = "333333333333333344"
MSG_ID = "777777777777777777"
WS_SHARED_ID = "99999999-8888-4777-8666-555555555555"


def _unwrap_jsonb(val: Any) -> Any:
    return val.obj if hasattr(val, "obj") else val


class _InMemoryContextMenuDB:
    """Transactional in-memory store for context-menu & inbound recovery tests."""

    def __init__(self, now: datetime | None = None) -> None:
        self.now: datetime = now or datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
        self.identities: dict[tuple[str, str], dict[str, Any]] = {}
        self.chat_bindings: dict[tuple[str, str], dict[str, Any]] = {}
        self.user_settings: dict[str, dict[str, Any]] = {}
        self.workspaces: dict[str, dict[str, Any]] = {}
        self.session_generations: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.inbound_events: dict[tuple[str, str], dict[str, Any]] = {}
        self.drafts: dict[str, dict[str, Any]] = {}
        self.conversation_responses: dict[str, dict[str, Any]] = {}

    def snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(
            {
                "identities": self.identities,
                "chat_bindings": self.chat_bindings,
                "user_settings": self.user_settings,
                "workspaces": self.workspaces,
                "session_generations": self.session_generations,
                "inbound_events": self.inbound_events,
                "drafts": self.drafts,
                "conversation_responses": self.conversation_responses,
            }
        )

    def restore(self, snap: dict[str, Any]) -> None:
        self.identities = snap["identities"]
        self.chat_bindings = snap["chat_bindings"]
        self.user_settings = snap["user_settings"]
        self.workspaces = snap["workspaces"]
        self.session_generations = snap["session_generations"]
        self.inbound_events = snap["inbound_events"]
        self.drafts = snap["drafts"]
        self.conversation_responses = snap["conversation_responses"]

    def make_conn(self) -> _FakeConn:
        return _FakeConn(self)


class _FakeCursor:
    def __init__(self, db: _InMemoryContextMenuDB) -> None:
        self.db = db
        self._one: dict[str, Any] | None = None
        self._all: list[dict[str, Any]] = []
        self.rowcount: int = 0

    async def __aenter__(self) -> _FakeCursor:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False

    async def fetchone(self) -> dict[str, Any] | None:
        return copy.deepcopy(self._one) if self._one is not None else None

    async def fetchall(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._all)

    async def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> None:
        norm = " ".join(sql.split()).upper()
        self._one = None
        self._all = []
        self.rowcount = 0

        if "PG_ADVISORY_XACT_LOCK" in norm:
            return

        if norm in ("SELECT NOW() AS DB_NOW", "SELECT CLOCK_TIMESTAMP() AS DB_NOW"):
            self._one = {"db_now": self.db.now}
            return

        # Identities
        if "FROM DALTON_CHANNEL_IDENTITIES" in norm:
            if "WHERE PLATFORM = 'DISCORD' AND PLATFORM_USER_ID = %S" in norm:
                (puid,) = params
                row = self.db.identities.get(("discord", str(puid)))
                self._one = dict(row) if row else None
                return
            if "WHERE PLATFORM = %S AND PLATFORM_USER_ID = %S" in norm:
                plat, puid = params
                row = self.db.identities.get((str(plat), str(puid)))
                self._one = dict(row) if row else None
                return

        # Chat bindings & user settings
        if "FROM DALTON_CHANNEL_CHAT_BINDINGS" in norm:
            plat, addr = params
            row = self.db.chat_bindings.get((str(plat), str(addr)))
            self._one = dict(row) if row else None
            return

        if "FROM DALTON_CHANNEL_USER_SETTINGS" in norm:
            (uid,) = params
            row = self.db.user_settings.get(str(uid))
            self._one = dict(row) if row else None
            return

        # Workspaces
        if "FROM WORKSPACES" in norm:
            (ws_id,) = params
            row = self.db.workspaces.get(str(ws_id))
            self._one = dict(row) if row else None
            return

        # Session generations
        if "INSERT INTO DALTON_CHANNEL_SESSION_GENERATIONS" in norm:
            plat, scope, uid = params
            key = (str(plat), str(scope), str(uid))
            if key not in self.db.session_generations:
                self.db.session_generations[key] = {
                    "platform": str(plat),
                    "scope_key": str(scope),
                    "dalton_user_id": str(uid),
                    "generation": 1,
                    "override_workspace_id": None,
                    "pending_interrupt": None,
                    "last_conversation_activity_at": None,
                    "selection_initialized_at": None,
                }
                self._one = {"platform": str(plat)}
                self.rowcount = 1
            return

        if "FROM DALTON_CHANNEL_SESSION_GENERATIONS" in norm:
            plat, scope, uid = params
            row = self.db.session_generations.get((str(plat), str(scope), str(uid)))
            if row:
                res = dict(row)
                res["db_now"] = self.db.now
                self._one = res
            return

        if "UPDATE DALTON_CHANNEL_SESSION_GENERATIONS" in norm:
            if "WHERE PLATFORM = 'DISCORD'" in norm:
                gen, ov_ws, pend, sel_init, last_act, upd, scope, uid = params
                key = ("discord", str(scope), str(uid))
            else:
                gen, ov_ws, pend, sel_init, last_act, upd, plat, scope, uid = params
                key = (str(plat), str(scope), str(uid))
            row = self.db.session_generations.get(key)
            if row:
                row["generation"] = gen
                row["override_workspace_id"] = ov_ws
                row["pending_interrupt"] = _unwrap_jsonb(pend)
                if row.get("selection_initialized_at") is None:
                    row["selection_initialized_at"] = sel_init
                row["last_conversation_activity_at"] = last_act
                row["updated_at"] = upd
                self.rowcount = 1
            return

        # Context menu drafts
        if "INSERT INTO DALTON_CHANNEL_CONTEXT_MENU_DRAFTS" in norm:
            (
                h,
                uid,
                puid,
                chat_type,
                chat_addr,
                guild_id,
                ch_id,
                ch_type,
                parent_id,
                target_msg_id,
                allow_pub,
            ) = params
            expires_at = self.db.now + timedelta(minutes=15)
            self.db.drafts[str(h)] = {
                "draft_nonce_hash": str(h),
                "platform": "discord",
                "dalton_user_id": str(uid),
                "clicker_platform_user_id": str(puid),
                "source_chat_type": str(chat_type),
                "source_chat_address": str(chat_addr),
                "source_guild_id": guild_id,
                "source_channel_id": str(ch_id),
                "source_channel_type": ch_type,
                "source_parent_channel_id": parent_id,
                "target_message_id": str(target_msg_id),
                "allow_public_thread": bool(allow_pub),
                "expires_at": expires_at,
                "consumed_at": None,
                "created_at": self.db.now,
            }
            self._one = {"expires_at": expires_at}
            self.rowcount = 1
            return

        if "SELECT * FROM DALTON_CHANNEL_CONTEXT_MENU_DRAFTS" in norm:
            (h,) = params
            row = self.db.drafts.get(str(h))
            self._one = dict(row) if row else None
            return

        if "UPDATE DALTON_CHANNEL_CONTEXT_MENU_DRAFTS SET CONSUMED_AT = NOW()" in norm:
            (h,) = params
            row = self.db.drafts.get(str(h))
            if row and row["consumed_at"] is None and row["expires_at"] > self.db.now:
                row["consumed_at"] = self.db.now
                self._one = {"consumed_at": row["consumed_at"]}
                self.rowcount = 1
            return

        if "DELETE FROM DALTON_CHANNEL_CONTEXT_MENU_DRAFTS" in norm:
            expired_hashes = [
                h
                for h, d in self.db.drafts.items()
                if d["consumed_at"] is None and d["expires_at"] < self.db.now
            ]
            for h in expired_hashes[:200]:
                del self.db.drafts[h]
            self.rowcount = len(expired_hashes[:200])
            return

        # Conversation responses lookup by request_key
        if "FROM CONVERSATION_RESPONSES WHERE REQUEST_KEY = %S" in norm:
            (rk,) = params
            row = self.db.conversation_responses.get(str(rk))
            self._one = dict(row) if row else None
            return

        # Inbound events
        if "INSERT INTO DALTON_CHANNEL_INBOUND_EVENTS" in norm:
            if "VALUES ( 'DISCORD'," in norm:
                (
                    msg_id,
                    rk,
                    uid,
                    chat_type,
                    chat_addr,
                    scope,
                    ws_id,
                    ext_tid,
                    gen,
                    raw_payload,
                ) = params
                key = ("discord", str(msg_id))
                if key not in self.db.inbound_events:
                    self.db.inbound_events[key] = {
                        "platform": "discord",
                        "message_id": str(msg_id),
                        "request_key": str(rk),
                        "dalton_user_id": str(uid),
                        "chat_type": str(chat_type),
                        "chat_address": str(chat_addr),
                        "thread_scope_key": str(scope),
                        "workspace_id": str(ws_id),
                        "external_thread_id": str(ext_tid),
                        "session_generation": int(gen),
                        "thread_id": None,
                        "run_id": None,
                        "status": "pending",
                        "fallback_pending": False,
                        "raw_payload": _unwrap_jsonb(raw_payload),
                        "event_kind": "message",
                        "created_at": self.db.now,
                        "updated_at": self.db.now,
                    }
                    self._one = dict(self.db.inbound_events[key])
                    self.rowcount = 1
                return
            plat, msg_id, rk, chat_type, chat_addr, scope, raw_payload = params
            key = (str(plat), str(msg_id))
            if key not in self.db.inbound_events:
                self.db.inbound_events[key] = {
                    "platform": str(plat),
                    "message_id": str(msg_id),
                    "request_key": str(rk),
                    "dalton_user_id": None,
                    "chat_type": str(chat_type),
                    "chat_address": str(chat_addr),
                    "thread_scope_key": str(scope),
                    "workspace_id": None,
                    "external_thread_id": None,
                    "session_generation": None,
                    "thread_id": None,
                    "run_id": None,
                    "status": "pending",
                    "fallback_pending": False,
                    "raw_payload": _unwrap_jsonb(raw_payload),
                    "event_kind": "message",
                    "created_at": self.db.now,
                    "updated_at": self.db.now,
                }
                self._one = dict(self.db.inbound_events[key])
                self.rowcount = 1
            return

        if "UPDATE DALTON_CHANNEL_INBOUND_EVENTS IE SET STATUS = 'ACCEPTED'" in norm:
            count = 0
            for row in self.db.inbound_events.values():
                if (
                    row["platform"] == "discord"
                    and row["message_id"].startswith("ctx:")
                    and row["status"] == "pending"
                    and row.get("run_id") is None
                    and row.get("request_key")
                ):
                    cr = self.db.conversation_responses.get(str(row["request_key"]))
                    if cr:
                        row["status"] = "accepted"
                        row["thread_id"] = cr["conversation_thread_id"]
                        row["run_id"] = str(cr["conversation_response_id"])
                        row["updated_at"] = self.db.now
                        count += 1
            self.rowcount = count
            return

        if (
            "UPDATE DALTON_CHANNEL_INBOUND_EVENTS SET STATUS = 'ACCEPTED', THREAD_ID = %S, RUN_ID = %S"
            in norm
        ):
            tid, rid, msg_id = params
            row = self.db.inbound_events.get(("discord", str(msg_id)))
            if row and row["status"] == "pending" and row.get("run_id") is None:
                row["status"] = "accepted"
                row["thread_id"] = tid
                row["run_id"] = str(rid)
                row["updated_at"] = self.db.now
                self._one = dict(row)
                self.rowcount = 1
            return

        if (
            "UPDATE DALTON_CHANNEL_INBOUND_EVENTS SET STATUS = 'FAILED', FALLBACK_PENDING = FALSE"
            in norm
        ):
            cutoff = self.db.now - timedelta(minutes=30)
            if "AND MESSAGE_ID = %S" in norm:
                patch_jb, msg_id = params
                patch = _unwrap_jsonb(patch_jb)
                row = self.db.inbound_events.get(("discord", str(msg_id)))
                if (
                    row
                    and row["status"] == "pending"
                    and row.get("run_id") is None
                    and row["created_at"] <= cutoff
                ):
                    row["status"] = "failed"
                    row["fallback_pending"] = False
                    row["raw_payload"] = {**(row.get("raw_payload") or {}), **patch}
                    row["updated_at"] = self.db.now
                    self._one = dict(row)
                    self.rowcount = 1
                return
            (patch_jb,) = params
            patch = _unwrap_jsonb(patch_jb)
            count = 0
            for row in self.db.inbound_events.values():
                if (
                    row["platform"] == "discord"
                    and row["message_id"].startswith("ctx:")
                    and row["status"] == "pending"
                    and row.get("run_id") is None
                    and row["created_at"] <= cutoff
                ):
                    row["status"] = "failed"
                    row["fallback_pending"] = False
                    row["raw_payload"] = {**(row.get("raw_payload") or {}), **patch}
                    row["updated_at"] = self.db.now
                    count += 1
            self.rowcount = count
            return

        if "FROM DALTON_CHANNEL_INBOUND_EVENTS" in norm:
            if "WHERE PLATFORM = %S AND MESSAGE_ID = %S" in norm:
                plat, msg_id = params
                row = self.db.inbound_events.get((str(plat), str(msg_id)))
                self._one = dict(row) if row else None
                return
            if "WHERE IE.STATUS IN" in norm:
                active_statuses = {"pending", "accepted", "streaming", "steered", "pending_resubmit"}
                self._all = [
                    dict(r)
                    for r in self.db.inbound_events.values()
                    if r.get("status") in active_statuses
                    or r.get("fallback_pending") is True
                    or r.get("command_reply_pending") is True
                    or r.get("command_effect_status") == "pending_cancel"
                ]
                return

        # Recovery queries returning empty sets for unrelated tables
        if any(
            tbl in norm
            for tbl in (
                "DALTON_CHANNEL_THREAD_WATCHES",
                "DALTON_CHANNEL_BACKGROUND_RUNS",
                "DALTON_CHANNEL_DELIVERIES",
                "DALTON_CHANNEL_AUTOMATION_RUNS",
                "DALTON_CHANNEL_INTERRUPT_RESUMES",
                "DALTON_CHANNEL_ACTION_TOKENS",
            )
        ):
            self._all = []
            self._one = None
            return


class _FakeConn:
    def __init__(self, db: _InMemoryContextMenuDB) -> None:
        self.db = db

    def cursor(self, **_kwargs: Any) -> _FakeCursor:
        return _FakeCursor(self.db)

    @asynccontextmanager
    async def transaction(self) -> Any:
        snap = self.db.snapshot()
        try:
            yield
        except Exception:
            self.db.restore(snap)
            raise


def _seed_base_db() -> _InMemoryContextMenuDB:
    db = _InMemoryContextMenuDB()
    alice_home = get_home_workspace_id(USER_ALICE)
    ext_home = get_home_workspace_id(USER_EXT)
    db.identities[("discord", DISCORD_ALICE)] = {"platform": "discord", "platform_user_id": DISCORD_ALICE, "user_id": USER_ALICE}
    db.identities[("discord", DISCORD_EXT)] = {"platform": "discord", "platform_user_id": DISCORD_EXT, "user_id": USER_EXT}
    db.workspaces[alice_home] = {"workspace_id": alice_home, "user_id": USER_ALICE, "status": "running", "name": "Home"}
    db.workspaces[ext_home] = {"workspace_id": ext_home, "user_id": USER_EXT, "status": "running", "name": "Home"}
    db.workspaces[WS_SHARED_ID] = {"workspace_id": WS_SHARED_ID, "user_id": USER_ALICE, "status": "running", "name": "Macro"}

    bound_addr = f"discord:{GUILD_ID}/{TEXT_CH_ID}"
    db.chat_bindings[("discord", bound_addr)] = {
        "platform": "discord",
        "chat_address": bound_addr,
        "chat_name": "#research",
        "workspace_id": None,
    }
    db.user_settings[USER_ALICE] = {
        "user_id": USER_ALICE,
        "apps": {"discord": {"chats": {bound_addr: {"name": "#research"}}}},
    }
    return db


def _patch_common(monkeypatch: pytest.MonkeyPatch, *, enabled: bool = True) -> None:
    verify_epoch = create_autospec(wx_db.verify_gateway_epoch_in_tx, return_value=1)
    monkeypatch.setattr(wx_db, "verify_gateway_epoch_in_tx", verify_epoch)

    async def _fake_tier(uid: str, **_kwargs: Any) -> str:
        return "external" if uid == USER_EXT else "internal"

    tier_mock = create_autospec(cg_db.get_user_tier, side_effect=_fake_tier)
    monkeypatch.setattr(cg_db, "get_user_tier", tier_mock)
    monkeypatch.setenv("DALTON_CHANNEL_CONTEXT_MENU_ENABLED", "true" if enabled else "false")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("BRAND_NAME", "Everflow")


# ---------------------------------------------------------------------------
# 1. Migration d069, settings switch, and capability registry
# ---------------------------------------------------------------------------


def test_d069_migration_single_head_no_business_imports_and_offline_sql() -> None:
    alembic_cfg = Config(str(REPO_ROOT / "src" / "dalton" / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(REPO_ROOT / "src" / "dalton" / "migrations"))
    script = ScriptDirectory.from_config(alembic_cfg)
    assert script.get_heads() == ["d069"]
    rev = script.get_revision("d069")
    assert rev is not None and rev.down_revision == "d067"

    tree = ast.parse(MIGRATION_D069_PATH.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not (alias.name == "src" or alias.name.startswith("src."))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not (mod == "src" or mod.startswith("src."))

    up = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            "src/dalton/alembic.ini",
            "upgrade",
            "d067:d069",
            "--sql",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert up.returncode == 0, f"alembic upgrade --sql failed:\n{up.stderr}"
    up_sql = up.stdout
    assert "SET LOCAL lock_timeout = '5s'" in up_sql
    assert "CREATE TABLE IF NOT EXISTS dalton_channel_context_menu_drafts" in up_sql
    assert "idx_dalton_channel_ctx_drafts_expires" in up_sql

    down = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            "src/dalton/alembic.ini",
            "downgrade",
            "d069:d067",
            "--sql",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert down.returncode == 0, f"alembic downgrade --sql failed:\n{down.stderr}"
    down_sql = down.stdout
    assert "DROP INDEX IF EXISTS idx_dalton_channel_ctx_drafts_expires" in down_sql
    assert "DROP TABLE IF EXISTS dalton_channel_context_menu_drafts" in down_sql


def test_context_menu_settings_switch_and_capability_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert DALTON_ROUTE_CAPABILITY_REGISTRY[
        ("channels_router.py", "internal_context_menu_prepare_endpoint")
    ] == (CapabilityId.CHANNEL_GATEWAY, CapabilityId.CHANNEL_DISCORD)
    assert DALTON_ROUTE_CAPABILITY_REGISTRY[
        ("channels_router.py", "internal_context_menu_consume_endpoint")
    ] == (CapabilityId.CHANNEL_GATEWAY, CapabilityId.CHANNEL_DISCORD)

    monkeypatch.delenv("DALTON_CHANNEL_CONTEXT_MENU_ENABLED", raising=False)
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    assert is_channel_context_menu_enabled() is True
    monkeypatch.setenv("DALTON_PROFILE", "core")
    assert is_channel_context_menu_enabled() is True

    monkeypatch.setenv("DALTON_CHANNEL_CONTEXT_MENU_ENABLED", "false")
    assert is_channel_context_menu_enabled() is False
    monkeypatch.setenv("DALTON_CHANNEL_CONTEXT_MENU_ENABLED", "1")
    assert is_channel_context_menu_enabled() is True


def test_context_menu_routes_return_404_when_discord_capability_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "true")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "false")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "test_svc_tok")

    app = FastAPI()
    app.include_router(channels_router, prefix="/api/v1/dalton")
    client = TestClient(app)

    headers = {
        "Authorization": "Bearer test_svc_tok",
        "X-Gateway-Epoch": "1",
    }
    resp_prepare = client.post(
        "/api/v1/dalton/channels/internal/context-menu/prepare",
        headers=headers,
        json={
            "clicker_platform_user_id": DISCORD_ALICE,
            "source_chat_type": "dm",
            "source_chat_address": "discord:@me",
            "source_channel_id": "999",
            "target_message_id": MSG_ID,
        },
    )
    assert resp_prepare.status_code == 404

    resp_consume = client.post(
        "/api/v1/dalton/channels/internal/context-menu/consume",
        headers=headers,
        json={
            "draft_nonce": "abc",
            "clicker_platform_user_id": DISCORD_ALICE,
            "delivery_mode": "dm",
        },
    )
    assert resp_consume.status_code == 404


# ---------------------------------------------------------------------------
# 2. prepare_discord_context_menu_draft
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prepare_allow_public_thread_rules_and_access_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_common(monkeypatch, enabled=True)
    db = _seed_base_db()
    conn = db.make_conn()

    # 1. Authorized GuildText (0) -> allow_public_thread=True, stores SHA-256 hash only
    res_text = await cg_db.prepare_discord_context_menu_draft(
        clicker_platform_user_id=DISCORD_ALICE,
        source_chat_type="group",
        source_chat_address=f"discord:{GUILD_ID}/{TEXT_CH_ID}",
        source_guild_id=GUILD_ID,
        source_channel_id=TEXT_CH_ID,
        source_channel_type=0,
        target_message_id=MSG_ID,
        gateway_epoch=1,
        require_gateway_epoch=True,
        conn=conn,
    )
    assert res_text["ok"] is True
    assert res_text["allow_public_thread"] is True
    assert res_text["brand_name"] == "Everflow"
    nonce = res_text["draft_nonce"]
    nonce_hash = hashlib.sha256(nonce.encode("utf-8")).hexdigest()
    assert nonce not in db.drafts
    assert nonce_hash in db.drafts
    assert db.drafts[nonce_hash]["allow_public_thread"] is True

    # 2. PublicThread (11) whose parent is authorized GuildText (0) -> allow_public_thread=True
    res_thread = await cg_db.prepare_discord_context_menu_draft(
        clicker_platform_user_id=DISCORD_ALICE,
        source_chat_type="group",
        source_chat_address=f"discord:{GUILD_ID}/{TEXT_CH_ID}",
        source_guild_id=GUILD_ID,
        source_channel_id=PUBLIC_THREAD_ID,
        source_channel_type=11,
        source_parent_channel_id=TEXT_CH_ID,
        source_parent_channel_type=0,
        target_message_id=MSG_ID,
        gateway_epoch=1,
        conn=conn,
    )
    assert res_thread["ok"] is True
    assert res_thread["allow_public_thread"] is True

    # 3. Announcement (5), AnnouncementThread (10), PrivateThread (12), PublicThread under Forum (15),
    #    unbound GuildText (0), and DM -> allow_public_thread=False
    for case in (
        {"source_chat_type": "group", "source_channel_id": ANNOUNCE_CH_ID, "source_channel_type": 5},
        {
            "source_chat_type": "group",
            "source_channel_id": PUBLIC_THREAD_ID,
            "source_channel_type": 10,
            "source_parent_channel_id": ANNOUNCE_CH_ID,
            "source_parent_channel_type": 5,
        },
        {
            "source_chat_type": "group",
            "source_channel_id": PUBLIC_THREAD_ID,
            "source_channel_type": 12,
            "source_parent_channel_id": TEXT_CH_ID,
            "source_parent_channel_type": 0,
        },
        {
            "source_chat_type": "group",
            "source_channel_id": PUBLIC_THREAD_ID,
            "source_channel_type": 11,
            "source_parent_channel_id": TEXT_CH_ID,
            "source_parent_channel_type": 15,
        },
        {"source_chat_type": "group", "source_channel_id": UNBOUND_CH_ID, "source_channel_type": 0},
        {"source_chat_type": "dm", "source_channel_id": "99999", "source_channel_type": 1},
    ):
        is_dm = case["source_chat_type"] == "dm"
        res = await cg_db.prepare_discord_context_menu_draft(
            clicker_platform_user_id=DISCORD_ALICE,
            source_chat_type=str(case["source_chat_type"]),
            source_chat_address="discord:@me" if is_dm else f"discord:{GUILD_ID}/{case['source_channel_id']}",
            source_guild_id=None if is_dm else GUILD_ID,
            source_channel_id=str(case["source_channel_id"]),
            source_channel_type=int(case["source_channel_type"]),
            source_parent_channel_id=case.get("source_parent_channel_id"),  # type: ignore[arg-type]
            source_parent_channel_type=case.get("source_parent_channel_type"),  # type: ignore[arg-type]
            target_message_id=MSG_ID,
            gateway_epoch=1,
            conn=conn,
        )
        assert res["ok"] is True
        assert res["allow_public_thread"] is False

    # 4. Unlinked user -> not_linked
    res_unlinked = await cg_db.prepare_discord_context_menu_draft(
        clicker_platform_user_id=DISCORD_BOB,
        source_chat_type="dm",
        source_chat_address="discord:@me",
        source_channel_id="999",
        target_message_id=MSG_ID,
        conn=conn,
    )
    assert res_unlinked["ok"] is False
    assert res_unlinked["deny_reason"] == "not_linked"

    # 5. External member in guild -> external_member_group_forbidden; in DM -> allowed
    res_ext_grp = await cg_db.prepare_discord_context_menu_draft(
        clicker_platform_user_id=DISCORD_EXT,
        source_chat_type="group",
        source_chat_address=f"discord:{GUILD_ID}/{TEXT_CH_ID}",
        source_guild_id=GUILD_ID,
        source_channel_id=TEXT_CH_ID,
        source_channel_type=0,
        target_message_id=MSG_ID,
        conn=conn,
    )
    assert res_ext_grp["ok"] is False
    assert res_ext_grp["deny_reason"] == "external_member_group_forbidden"

    res_ext_dm = await cg_db.prepare_discord_context_menu_draft(
        clicker_platform_user_id=DISCORD_EXT,
        source_chat_type="dm",
        source_chat_address="discord:@me",
        source_channel_id="8888",
        source_channel_type=1,
        target_message_id=MSG_ID,
        conn=conn,
    )
    assert res_ext_dm["ok"] is True
    assert res_ext_dm["allow_public_thread"] is False


# ---------------------------------------------------------------------------
# 3. consume_discord_context_menu_draft
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_consume_atomic_inbound_insert_multi_click_and_rollback_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_common(monkeypatch, enabled=True)
    db = _seed_base_db()
    conn = db.make_conn()

    # Prepare two independent drafts for the SAME source Discord message
    # (p1 includes a Discord Category parent_id on a GuildText channel; dest must stay TEXT_CH_ID)
    p1 = await cg_db.prepare_discord_context_menu_draft(
        clicker_platform_user_id=DISCORD_ALICE,
        source_chat_type="group",
        source_chat_address=f"discord:{GUILD_ID}/{TEXT_CH_ID}",
        source_guild_id=GUILD_ID,
        source_channel_id=TEXT_CH_ID,
        source_channel_type=0,
        source_parent_channel_id="999999999999999999",
        target_message_id=MSG_ID,
        conn=conn,
    )
    p2 = await cg_db.prepare_discord_context_menu_draft(
        clicker_platform_user_id=DISCORD_ALICE,
        source_chat_type="group",
        source_chat_address=f"discord:{GUILD_ID}/{TEXT_CH_ID}",
        source_guild_id=GUILD_ID,
        source_channel_id=TEXT_CH_ID,
        source_channel_type=0,
        target_message_id=MSG_ID,
        conn=conn,
    )
    assert p1["draft_nonce"] != p2["draft_nonce"]

    # First click -> public_thread
    c1 = await cg_db.consume_discord_context_menu_draft(
        draft_nonce=p1["draft_nonce"],
        clicker_platform_user_id=DISCORD_ALICE,
        delivery_mode="public_thread",
        question="分析一下财报指引",
        conn=conn,
    )
    assert c1["ok"] is True
    h1 = hashlib.sha256(p1["draft_nonce"].encode("utf-8")).hexdigest()
    expected_msg_id_1 = f"ctx:{h1[:32]}"
    expected_req_key_1 = str(uuid5(cg_db.DALTON_CHANNEL_NAMESPACE, f"discord:{expected_msg_id_1}"))
    assert c1["inbound_message_id"] == expected_msg_id_1
    assert c1["request_key"] == expected_req_key_1
    assert c1["chat_type"] == "group"
    assert c1["chat_address"] == f"discord:{GUILD_ID}/{TEXT_CH_ID}"
    assert c1["dest_channel_id"] == TEXT_CH_ID
    assert c1["thread_scope_key"] == f"chat:{GUILD_ID}/{TEXT_CH_ID}:topic:{expected_msg_id_1}"
    assert db.drafts[h1]["consumed_at"] is not None
    assert ("discord", expected_msg_id_1) in db.inbound_events
    assert db.inbound_events[("discord", expected_msg_id_1)]["raw_payload"]["kind"] == "discord_context_menu"

    # Second click on the same source message -> distinct inbound row & scope
    c2 = await cg_db.consume_discord_context_menu_draft(
        draft_nonce=p2["draft_nonce"],
        clicker_platform_user_id=DISCORD_ALICE,
        delivery_mode="public_thread",
        question="补充看下毛利率",
        conn=conn,
    )
    assert c2["ok"] is True
    assert c2["inbound_message_id"] != c1["inbound_message_id"]
    assert c2["thread_scope_key"] != c1["thread_scope_key"]
    assert len(db.inbound_events) == 2

    # Replay consume of p1 -> draft_already_consumed, no extra inbound rows
    c1_dup = await cg_db.consume_discord_context_menu_draft(
        draft_nonce=p1["draft_nonce"],
        clicker_platform_user_id=DISCORD_ALICE,
        delivery_mode="public_thread",
        conn=conn,
    )
    assert c1_dup["ok"] is False
    assert c1_dup["deny_reason"] == "draft_already_consumed"
    assert len(db.inbound_events) == 2

    # Expired draft (after 15 minutes) -> draft_expired & transaction rolled back (no inbound row inserted)
    p3 = await cg_db.prepare_discord_context_menu_draft(
        clicker_platform_user_id=DISCORD_ALICE,
        source_chat_type="dm",
        source_chat_address="discord:@me",
        source_channel_id="999",
        source_channel_type=1,
        target_message_id=MSG_ID,
        conn=conn,
    )
    db.now = db.now + timedelta(minutes=16)
    c3 = await cg_db.consume_discord_context_menu_draft(
        draft_nonce=p3["draft_nonce"],
        clicker_platform_user_id=DISCORD_ALICE,
        delivery_mode="dm",
        conn=conn,
    )
    assert c3["ok"] is False
    assert c3["deny_reason"] == "draft_expired"
    assert len(db.inbound_events) == 2

    # Clicker mismatch -> clicker_mismatch & zero inbound writes
    p4 = await cg_db.prepare_discord_context_menu_draft(
        clicker_platform_user_id=DISCORD_ALICE,
        source_chat_type="dm",
        source_chat_address="discord:@me",
        source_channel_id="999",
        source_channel_type=1,
        target_message_id=MSG_ID,
        conn=conn,
    )
    c4_wrong_user = await cg_db.consume_discord_context_menu_draft(
        draft_nonce=p4["draft_nonce"],
        clicker_platform_user_id=DISCORD_EXT,
        delivery_mode="dm",
        conn=conn,
    )
    assert c4_wrong_user["ok"] is False
    assert c4_wrong_user["deny_reason"] == "clicker_mismatch"
    assert len(db.inbound_events) == 2


@pytest.mark.asyncio
async def test_consume_falls_back_to_home_when_workspace_write_revoked_and_switch_blocks_new_drafts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_common(monkeypatch, enabled=True)
    db = _seed_base_db()
    conn = db.make_conn()

    # Alice's DM session currently points to a workspace she later loses write access to
    revoked_ws_id = "88888888-7777-4666-8555-444444444444"
    db.session_generations[("discord", f"dm:{DISCORD_ALICE}", USER_ALICE)] = {
        "platform": "discord",
        "scope_key": f"dm:{DISCORD_ALICE}",
        "dalton_user_id": USER_ALICE,
        "generation": 2,
        "override_workspace_id": revoked_ws_id,
        "pending_interrupt": None,
        "last_conversation_activity_at": db.now,
        "selection_initialized_at": db.now,
    }
    p = await cg_db.prepare_discord_context_menu_draft(
        clicker_platform_user_id=DISCORD_ALICE,
        source_chat_type="dm",
        source_chat_address="discord:@me",
        source_channel_id="999",
        source_channel_type=1,
        target_message_id=MSG_ID,
        conn=conn,
    )
    # revoked_ws_id is absent from db.workspaces -> write permission denied -> falls back to Home
    c = await cg_db.consume_discord_context_menu_draft(
        draft_nonce=p["draft_nonce"],
        clicker_platform_user_id=DISCORD_ALICE,
        delivery_mode="dm",
        conn=conn,
    )
    assert c["ok"] is True
    assert c["workspace_id"] == get_home_workspace_id(USER_ALICE)
    assert c["generation"] == 3

    # Disabling switch blocks both prepare and consume
    monkeypatch.setenv("DALTON_CHANNEL_CONTEXT_MENU_ENABLED", "false")
    p_off = await cg_db.prepare_discord_context_menu_draft(
        clicker_platform_user_id=DISCORD_ALICE,
        source_chat_type="dm",
        source_chat_address="discord:@me",
        source_channel_id="999",
        target_message_id=MSG_ID,
        conn=conn,
    )
    assert p_off["ok"] is False
    assert p_off["deny_reason"] == "context_menu_disabled"
    c_off = await cg_db.consume_discord_context_menu_draft(
        draft_nonce=p["draft_nonce"],
        clicker_platform_user_id=DISCORD_ALICE,
        delivery_mode="dm",
        conn=conn,
    )
    assert c_off["ok"] is False
    assert c_off["deny_reason"] == "context_menu_disabled"


# ---------------------------------------------------------------------------
# 4. I-1 replay & recover_channel_state for ctx: rows and expired drafts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_i1_replay_and_startup_recovery_backfill_expire_and_cleanup_drafts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_common(monkeypatch, enabled=True)
    db = _seed_base_db()
    conn = db.make_conn()

    # Lock Alice's DM session to writable WS_SHARED_ID before consuming
    db.session_generations[("discord", f"dm:{DISCORD_ALICE}", USER_ALICE)] = {
        "platform": "discord",
        "scope_key": f"dm:{DISCORD_ALICE}",
        "dalton_user_id": USER_ALICE,
        "generation": 1,
        "override_workspace_id": WS_SHARED_ID,
        "pending_interrupt": None,
        "last_conversation_activity_at": db.now,
        "selection_initialized_at": db.now,
    }

    # Draft A: submitted near 14m59s -> gateway crashes AFTER /messages created conversation_responses row
    p_a = await cg_db.prepare_discord_context_menu_draft(
        clicker_platform_user_id=DISCORD_ALICE,
        source_chat_type="dm",
        source_chat_address="discord:@me",
        source_channel_id="999",
        source_channel_type=1,
        target_message_id=MSG_ID,
        conn=conn,
    )
    db.now = db.now + timedelta(minutes=14, seconds=59)
    c_a = await cg_db.consume_discord_context_menu_draft(
        draft_nonce=p_a["draft_nonce"],
        clicker_platform_user_id=DISCORD_ALICE,
        delivery_mode="dm",
        conn=conn,
    )
    assert c_a["ok"] is True
    assert c_a["workspace_id"] == WS_SHARED_ID
    admitted_tid = "aaaaaaaa-1111-4111-8111-111111111111"
    admitted_rid = "bbbbbbbb-2222-4222-8222-222222222222"
    db.conversation_responses[c_a["request_key"]] = {
        "conversation_thread_id": admitted_tid,
        "conversation_response_id": admitted_rid,
        "status": "in_progress",
    }

    # Draft B: consumed into pending, no run ever created, will age past 30m
    p_b = await cg_db.prepare_discord_context_menu_draft(
        clicker_platform_user_id=DISCORD_ALICE,
        source_chat_type="dm",
        source_chat_address="discord:@me",
        source_channel_id="999",
        source_channel_type=1,
        target_message_id=MSG_ID,
        conn=conn,
    )
    c_b = await cg_db.consume_discord_context_menu_draft(
        draft_nonce=p_b["draft_nonce"],
        clicker_platform_user_id=DISCORD_ALICE,
        delivery_mode="dm",
        conn=conn,
    )
    assert c_b["ok"] is True

    # Draft C: unconsumed draft that will expire before startup recovery
    p_c = await cg_db.prepare_discord_context_menu_draft(
        clicker_platform_user_id=DISCORD_ALICE,
        source_chat_type="dm",
        source_chat_address="discord:@me",
        source_channel_id="999",
        source_channel_type=1,
        target_message_id=MSG_ID,
        conn=conn,
    )
    h_c = hashlib.sha256(p_c["draft_nonce"].encode("utf-8")).hexdigest()

    # Advance 35 minutes (both A and B are >30m old; A has an existing run so MUST backfill, NOT expire; B MUST expire!)
    db.now = db.now + timedelta(minutes=35)

    # Draft D: fresh (<30m) pending ctx: row should stay pending for gateway recovery
    p_d = await cg_db.prepare_discord_context_menu_draft(
        clicker_platform_user_id=DISCORD_ALICE,
        source_chat_type="dm",
        source_chat_address="discord:@me",
        source_channel_id="999",
        source_channel_type=1,
        target_message_id=MSG_ID,
        conn=conn,
    )
    c_d = await cg_db.consume_discord_context_menu_draft(
        draft_nonce=p_d["draft_nonce"],
        clicker_platform_user_id=DISCORD_ALICE,
        delivery_mode="dm",
        conn=conn,
    )
    assert c_d["ok"] is True

    # Test I-1 replay directly on A (backfills existing run despite >30m age!)
    replay_a = await cg_db.register_and_resolve_inbound(
        platform="discord",
        platform_user_id=DISCORD_ALICE,
        chat_type="dm",
        chat_address="discord:@me",
        thread_scope_key=c_a["thread_scope_key"],
        message_id=c_a["inbound_message_id"],
        request_key=c_a["request_key"],
        conn=conn,
    )
    assert replay_a["allowed"] is True
    assert replay_a["existing_status"] == "accepted"
    assert replay_a["thread_id"] == admitted_tid
    assert replay_a["run_id"] == admitted_rid
    assert replay_a["workspace_id"] == WS_SHARED_ID

    # Test startup recovery reconciliation: expires B (>30m pending), keeps D (<30m pending), deletes expired unconsumed C
    recovered = await cg_db.recover_channel_state(
        mode="startup",
        gateway_epoch=1,
        require_gateway_epoch=True,
        conn=conn,
    )
    assert db.inbound_events[("discord", c_b["inbound_message_id"])]["status"] == "failed"
    assert db.inbound_events[("discord", c_b["inbound_message_id"])]["fallback_pending"] is False
    assert (
        db.inbound_events[("discord", c_b["inbound_message_id"])]["raw_payload"]["deny_reason"]
        == "context_menu_dispatch_expired"
    )
    assert h_c not in db.drafts  # Expired unconsumed draft cleaned up

    recovered_msg_ids = {row["message_id"] for row in recovered["inbound_events"]}
    assert c_a["inbound_message_id"] in recovered_msg_ids  # Backfilled accepted run
    assert c_d["inbound_message_id"] in recovered_msg_ids  # Fresh pending ctx: row
    assert c_b["inbound_message_id"] not in recovered_msg_ids  # Expired to failed

    # Test I-1 replay revokes access if locked workspace write permission is later lost
    del db.workspaces[WS_SHARED_ID]
    replay_d_revoked = await cg_db.register_and_resolve_inbound(
        platform="discord",
        platform_user_id=DISCORD_ALICE,
        chat_type="dm",
        chat_address="discord:@me",
        thread_scope_key=c_d["thread_scope_key"],
        message_id=c_d["inbound_message_id"],
        request_key=c_d["request_key"],
        conn=conn,
    )
    assert replay_d_revoked["allowed"] is False
    assert replay_d_revoked["deny_reason"] == "workspace_write_denied"
