"""Unit tests for Channel Phase 2 Batch 2: DM chart_layer snapshots, cross-process timing, and Core tiering.

Covers §2.3, §4.1, §6.2, and Lead Pre-Dev Decisions #1 and #2:
- Decision #1: Same-tx ``pending`` persistence on both sync ``layers._publish`` and background
  ``command_runs.finalize`` / ``settle``, two-process settle vs report delivery via Postgres,
  render-worker crash leaving ``pending`` and 10-minute stale cleanup marking ``failed``.
- Decision #2: Two-tier Core tests — (1) default ``DALTON_PROFILE=core`` keeps snapshot routes
  and capture gates closed; (2) explicit ``CHANNEL_GATEWAY`` + platform sub-capability in Core
  uses built-in ``DALTON_CHAT_UPLOAD_STORAGE_*`` (MinIO) with ``create_autospec`` S3 stand-in.
- Main-loop async OHLCV prefetch (``DailyCacheService`` / ``IntradayCacheService``) + pure
  in-memory sync closure ``backend_market_bars_tool`` on worker thread.
- Deployment-wide concurrency control via Postgres advisory lock slots (max 2 + slot timeout).
- Shared ``headless_browser`` chart rendering: context-level routing via ``gated_context``,
  aborting non-``HOST`` requests, ``CHARTKIT_RENDER_DIR`` resolution, and timeout/cancel closing
  only the current ``BrowserContext`` before releasing the render slot lock.
- DM-only auth, strict snapshot key regex, owner active binding, outbound-blocked guard, and
  object sha256 integrity checks.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import pytest
from chartkit import _renderer as ck_renderer
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from harness.core.sandbox.jobs.protocol import JobState
from harness.core.sandbox.jobs.protocol import Outbox
from harness.core.sandbox.runtime import SandboxRuntime
from src.dalton import channel_chart_snapshots as ccs
from src.dalton import channel_snapshot_storage as css
from src.dalton import chat_upload_storage as cus
from src.dalton.app import channels_router as ch_router_mod
from src.dalton.colleague_outbound_guard import OUTBOUND_BLOCKED_METADATA_KEY
from src.dalton.database import channel_gateway as cg_db
from src.dalton.database import weixin_multi_account as wx_db
from src.server.database.runs import command_runs as cr_db
from src.server.models.chart_layer import ChartRef, CommandOutbox, LayerRef
from src.server.services.cache.daily_cache_service import DailyCacheService
from src.server.services.cache.intraday_cache_service import IntradayCacheService
from src.server.services.commands import settle as cmd_settle
from src.server.services.history.projector import messages_to_history_events
from src.tools.chart_annotation import layers as chart_layers_mod

THREAD_ID = "11111111-1111-4111-8111-111111111111"
OTHER_THREAD_ID = "22222222-2222-4222-8222-222222222222"
WORKSPACE_ID = "33333333-3333-4333-8333-333333333333"
RUN_ID = "run-b2-1"
REPORT_RUN_ID = "run-b2-report-2"
USER_ID = "user-alice"
SERVICE_TOKEN = "batch2-unit-test-service-token-32bytes"

VALID_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)
VALID_SHA256 = hashlib.sha256(VALID_PNG).hexdigest()


class _FakeS3ClientSpec:
    """Typed spec interface mirroring boto3 S3 client methods used by snapshot storage."""

    def put_object(
        self,
        *,
        Bucket: str,
        Key: str,
        Body: bytes,
        ContentType: str,
        ContentLength: int,
        ACL: str | None = None,
    ) -> dict[str, Any]: ...

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]: ...

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]: ...

    def create_bucket(self, *, Bucket: str) -> dict[str, Any]: ...


def _make_autospec_s3_client(store: dict[tuple[str, str], bytes]) -> Any:
    """Create a signature-preserving S3 client stand-in backed by an in-memory dict."""
    client = create_autospec(_FakeS3ClientSpec, instance=True)

    def _put_object(
        *,
        Bucket: str,
        Key: str,
        Body: bytes,
        ContentType: str,
        ContentLength: int,
        ACL: str | None = None,
    ) -> dict[str, Any]:
        assert ContentType == "image/png"
        assert ContentLength == len(Body)
        assert ACL == "private"
        store[(Bucket, Key)] = bytes(Body)
        return {"ETag": '"test-etag"'}

    def _get_object(*, Bucket: str, Key: str) -> dict[str, Any]:
        data = store.get((Bucket, Key))
        if data is None:
            err = RuntimeError("NoSuchKey")
            err.response = {"Error": {"Code": "NoSuchKey"}}  # type: ignore[attr-defined]
            raise err
        return {"Body": io.BytesIO(data)}

    def _delete_object(*, Bucket: str, Key: str) -> dict[str, Any]:
        store.pop((Bucket, Key), None)
        return {}

    client.put_object.side_effect = _put_object
    client.get_object.side_effect = _get_object
    client.delete_object.side_effect = _delete_object
    client.create_bucket.return_value = {}
    return client


class _SharedPostgresStore:
    """In-memory Postgres shared across simulated Worker Process A and Worker Process B."""

    def __init__(self) -> None:
        self.responses: dict[str, dict[str, Any]] = {}
        self.queries: dict[tuple[str, int], dict[str, Any]] = {}
        self.commands: dict[str, dict[str, Any]] = {}
        self.inbound_events: list[dict[str, Any]] = []
        self.thread_watches: list[dict[str, Any]] = []
        self.deliveries: list[dict[str, Any]] = []
        self.identities: dict[tuple[str, str], dict[str, Any]] = {}
        self.weixin_accounts: dict[str, dict[str, Any]] = {}
        self.chart_annotations: list[tuple[Any, ...]] = []
        self.advisory_locks: set[int] = set()

    def make_conn(self) -> _SharedPgConn:
        return _SharedPgConn(self)


class _SharedPgCursor:
    def __init__(self, db: _SharedPostgresStore) -> None:
        self._db = db
        self._one: Any = None
        self._all: list[Any] = []

    async def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> None:
        norm = " ".join(sql.split()).upper()
        self._one = None
        self._all = []

        if "SELECT PG_TRY_ADVISORY_LOCK" in norm:
            key = int(params[0])
            if key in self._db.advisory_locks:
                self._one = (False,)
            else:
                self._db.advisory_locks.add(key)
                self._one = (True,)
            return

        if "SELECT PG_ADVISORY_UNLOCK" in norm:
            key = int(params[0])
            self._db.advisory_locks.discard(key)
            self._one = (True,)
            return

        if "SELECT METADATA FROM CONVERSATION_RESPONSES WHERE CONVERSATION_RESPONSE_ID = %S" in norm:
            rid = str(params[0])
            tid = str(params[1]) if len(params) > 1 else None
            row = self._db.responses.get(rid)
            if row and (tid is None or row["thread_id"] == tid):
                self._one = {"metadata": json.loads(json.dumps(row["metadata"]))}
            return

        if "UPDATE CONVERSATION_RESPONSES SET METADATA = %S::JSONB" in norm:
            meta_json, rid = params[0], str(params[1])
            if rid in self._db.responses:
                self._db.responses[rid]["metadata"] = json.loads(meta_json)
            return

        if "WHERE METADATA ? 'CHART_SNAPSHOTS'" in norm:
            out: list[dict[str, Any]] = []
            for rid, row in self._db.responses.items():
                snaps = (row.get("metadata") or {}).get("chart_snapshots")
                if isinstance(snaps, list) and any(
                    isinstance(s, dict) and s.get("status") == "pending" for s in snaps
                ):
                    out.append(
                        {
                            "conversation_response_id": rid,
                            "metadata": json.loads(json.dumps(row["metadata"])),
                        }
                    )
            self._all = out
            return

        if "FROM CONVERSATION_RESPONSES R" in norm and "JOIN CONVERSATION_THREADS T" in norm:
            rid = str(params[0])
            row = self._db.responses.get(rid)
            if row:
                self._one = {
                    "conversation_response_id": rid,
                    "thread_id": row["thread_id"],
                    "metadata": json.loads(json.dumps(row["metadata"])),
                    "owner_user_id": row["owner_user_id"],
                }
            return

        if "FROM CONVERSATION_RESPONSES R" in norm and "JOIN CONVERSATION_QUERIES Q" in norm:
            rid, tid = str(params[0]), str(params[1])
            row = self._db.responses.get(rid)
            if row and row["thread_id"] == tid:
                q_row = self._db.queries.get((tid, int(row.get("turn_index", 1))))
                if q_row:
                    self._one = {"metadata": json.loads(json.dumps(q_row["metadata"]))}
            return

        if "FROM COMMAND_RUNS" in norm and "WHERE COMMAND_ID = %S" in norm:
            cmd_id, tid = str(params[0]), str(params[1])
            cmd = self._db.commands.get(cmd_id)
            if cmd and cmd["conversation_thread_id"] == tid:
                self._one = {"source_run_id": cmd.get("run_id")}
            return

        if "FROM CONVERSATION_RESPONSES" in norm and "WHERE CONVERSATION_RESPONSE_ID = %S" in norm:
            rid = str(params[0])
            tid = str(params[1]) if len(params) > 1 else None
            row = self._db.responses.get(rid)
            if row and (tid is None or row["thread_id"] == tid):
                self._one = {
                    "conversation_response_id": rid,
                    "thread_id": row["thread_id"],
                    "metadata": json.loads(json.dumps(row["metadata"])),
                }
            return

        if "FROM DALTON_CHANNEL_INBOUND_EVENTS" in norm:
            if norm.startswith("SELECT THREAD_SCOPE_KEY FROM DALTON_CHANNEL_INBOUND_EVENTS"):
                tid = str(params[0])
                for ev in reversed(self._db.inbound_events):
                    if ev["thread_id"] == tid:
                        self._one = {"thread_scope_key": ev.get("thread_scope_key")}
                        return
                return
            assert "CHAT_ADDRESS" in norm, f"Expected chat_address column, got SQL: {norm}"
            tid = str(params[-1])
            for ev in reversed(self._db.inbound_events):
                if ev["thread_id"] == tid:
                    row = dict(ev)
                    row.setdefault("target_address", row.get("chat_address"))
                    self._one = row
                    return
            return

        if "FROM DALTON_CHANNEL_BACKGROUND_RUNS" in norm:
            return

        if "FROM DALTON_CHANNEL_THREAD_WATCHES" in norm:
            tid = str(params[0])
            matched_w = [dict(w) for w in self._db.thread_watches if w["thread_id"] == tid]
            self._all = matched_w
            self._one = matched_w[0] if matched_w else None
            return

        if "FROM DALTON_CHANNEL_AUTOMATION_RUNS" in norm:
            return

        if "FROM DALTON_CHANNEL_DELIVERIES" in norm:
            if "WHERE DELIVERY_KEY = %S" in norm and params:
                dkey = str(params[0])
                matched = [
                    dict(d)
                    for d in reversed(self._db.deliveries)
                    if d.get("delivery_key") == dkey
                ]
                self._all = matched
                self._one = matched[0] if matched else None
                return
            if "WHERE RUN_ID = %S" in norm:
                rid = str(params[0])
                uid = str(params[1]) if len(params) > 2 else None
                plat = str(params[2]) if len(params) > 2 else (str(params[1]) if len(params) > 1 else "")
                matched = [
                    dict(d)
                    for d in reversed(self._db.deliveries)
                    if d.get("run_id") == rid
                    and (not uid or d.get("user_id") == uid)
                    and (not plat or d.get("platform") == plat)
                    and ("STATUS = 'IN_FLIGHT'" not in norm or d.get("status", "in_flight") == "in_flight")
                ]
                self._all = matched
                self._one = matched[0] if matched else None
                return
            if "WHERE THREAD_ID = %S" in norm:
                tid = str(params[0])
                self._all = [dict(d) for d in self._db.deliveries if d.get("thread_id") == tid]
            return

        if "FROM DALTON_CHANNEL_WEIXIN_ACCOUNTS" in norm:
            assert "WHERE USER_ID = %S" in norm, f"Expected user_id column, got SQL: {sql}"
            uid = str(params[0])
            acct = self._db.weixin_accounts.get(uid)
            if acct:
                self._one = dict(acct)
            return

        if "FROM DALTON_CHANNEL_WEIXIN_CONFIG" in norm or "INTO DALTON_CHANNEL_WEIXIN_CONFIG" in norm:
            self._one = {
                "singleton_id": 1,
                "enabled": True,
                "allow_external": None,
                "accounts_revision": 1,
            }
            return

        if "FROM DALTON_CHANNEL_IDENTITIES" in norm:
            uid, plat = str(params[0]), str(params[1])
            row = self._db.identities.get((uid, plat))
            if row:
                self._one = dict(row)
            return

    async def fetchone(self) -> Any:
        return self._one

    async def fetchall(self) -> list[Any]:
        return list(self._all)


class _SharedPgConn:
    def __init__(self, db: _SharedPostgresStore) -> None:
        self._db = db

    @asynccontextmanager
    async def cursor(self, **_kwargs: Any):
        yield _SharedPgCursor(self._db)

    @asynccontextmanager
    async def transaction(self):
        yield


def _enable_channels_env(monkeypatch: pytest.MonkeyPatch, *, profile: str = "everflow") -> None:
    if profile == "core":
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("APP_ENV", "core")
    else:
        monkeypatch.delenv("DALTON_PROFILE", raising=False)
        monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_ENABLED", "true")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "true")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "true")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "true")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_WEIXIN", "true")


def _sample_layer_body(layer_id: str = "layer-nvda-1") -> dict[str, Any]:
    return {
        "id": layer_id,
        "symbol": "NVDA",
        "timeframe": "1day",
        "title": "NVDA 日线关键位",
        "levels": [{"price": 120.5, "title": "Support"}],
        "markers": [{"time": "2026-11-20", "position": "aboveBar", "text": "Breakout"}],
    }


def _sample_layer_ref(layer_id: str = "layer-nvda-1") -> LayerRef:
    return ChartRef.of(WORKSPACE_ID, "NVDA", "1day").layer(layer_id)


# ---------------------------------------------------------------------------
# 1. Lead Decision #1: Two-process command settle vs report delivery & worker crash
# ---------------------------------------------------------------------------


def test_two_process_background_command_settle_pending_then_ready_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Process A finalizes command_runs + commits pending in same tx; Process B reads pending,
    then after Process A finishes background render, Process B reads ready and downloads PNG."""
    _enable_channels_env(monkeypatch)
    shared_db = _SharedPostgresStore()
    shared_db.responses[RUN_ID] = {
        "thread_id": THREAD_ID,
        "owner_user_id": USER_ID,
        "turn_index": 1,
        "metadata": {},
    }
    shared_db.responses[REPORT_RUN_ID] = {
        "thread_id": THREAD_ID,
        "owner_user_id": USER_ID,
        "turn_index": 2,
        "metadata": {},
    }
    shared_db.queries[(THREAD_ID, 2)] = {
        "metadata": {
            "report_source": {
                "kind": "command_report",
                "command_id": "cmd-bg-1",
            }
        }
    }
    shared_db.commands["cmd-bg-1"] = {
        "command_id": "cmd-bg-1",
        "conversation_thread_id": THREAD_ID,
        "run_id": RUN_ID,
        "user_id": USER_ID,
        "workspace_id": WORKSPACE_ID,
    }
    shared_db.inbound_events.append(
        {
            "thread_id": THREAD_ID,
            "chat_type": "dm",
            "platform": "feishu",
            "chat_address": "feishu:@me",
        }
    )
    shared_db.identities[(USER_ID, "feishu")] = {
        "user_id": USER_ID,
        "platform": "feishu",
        "platform_user_id": "ou_alice",
    }

    s3_store: dict[tuple[str, str], bytes] = {}
    s3_client = _make_autospec_s3_client(s3_store)
    monkeypatch.setattr(cus, "_get_client", lambda: s3_client)
    monkeypatch.setattr(cus, "_bucket_name", lambda: "chat-uploads")
    monkeypatch.setattr(cus, "is_chat_upload_storage_configured", lambda: True)
    monkeypatch.setattr(
        cg_db,
        "check_team_member_status_live",
        create_autospec(cg_db.check_team_member_status_live, return_value="active"),
    )

    @asynccontextmanager
    async def _open_shared_conn(existing: Any = None):
        yield existing if existing is not None else shared_db.make_conn()

    monkeypatch.setattr(ccs, "get_db_connection", _open_shared_conn)

    ref = _sample_layer_ref("layer-nvda-1")
    body = _sample_layer_body("layer-nvda-1")
    outbox = CommandOutbox(
        rows=[(ref, body)],
        report="Published NVDA layer",
        layers=[ref.artifact("NVDA 日线关键位", None, None)],
    )

    async def _run() -> None:
        # Process A: command_runs.finalize commits layers + pending snapshot in SAME transaction
        proc_a_conn = shared_db.make_conn()
        cmd_row = {
            "command_id": "cmd-bg-1",
            "conversation_thread_id": THREAD_ID,
            "run_id": RUN_ID,
            "user_id": USER_ID,
            "outbox_layers": list(outbox.layers or []),
        }
        await cr_db._register_pending_command_chart_snapshots(proc_a_conn, cmd_row, outbox.rows)
        assert cmd_row.get("_pending_chart_snapshots")

        # Process B (different connection, serving report_back turn REPORT_RUN_ID) polls status -> sees pending
        status_before = await ccs.get_run_chart_snapshots_status(
            run_id=REPORT_RUN_ID,
            thread_id=THREAD_ID,
            platform="feishu",
        )
        assert status_before["has_pending"] is True
        assert len(status_before["snapshots"]) == 1
        assert status_before["snapshots"][0]["status"] == "pending"
        assert status_before["snapshots"][0]["command_id"] == "cmd-bg-1"

        # Process A completes background render and uploads PNG
        async def _fake_prefetch(**_kw: Any) -> dict[str, Any]:
            return {
                "symbol": "NVDA",
                "timezone": "America/New_York",
                "source": "cache",
                "currency": "USD",
                "data": [
                    {
                        "date": "2026-11-20",
                        "open": 120.0,
                        "high": 125.0,
                        "low": 119.0,
                        "close": 124.0,
                        "volume": 1000000.0,
                    }
                ],
            }

        async def _fake_render(*, out_path: str, **_kw: Any) -> Any:
            await asyncio.to_thread(Path(out_path).write_bytes, VALID_PNG)
            return SimpleNamespace(size=(1200, 720))

        @asynccontextmanager
        async def _fake_slot(**_kw: Any):
            yield 0

        render_res = await ccs.render_and_store_chart_snapshot(
            thread_id=THREAD_ID,
            run_id=RUN_ID,
            user_id=USER_ID,
            ref=ref,
            layer_body=body,
            prefetch_fn=_fake_prefetch,
            render_fn=_fake_render,
            slot_ctx_fn=_fake_slot,
        )
        assert render_res["status"] == "ready"
        snap_key = render_res["snapshot_key"]

        # Process B polls again -> sees ready via command_report linkage and downloads verified PNG
        status_after = await ccs.get_run_chart_snapshots_status(
            run_id=REPORT_RUN_ID,
            thread_id=THREAD_ID,
            platform="feishu",
        )
        assert status_after["has_pending"] is False
        assert status_after["snapshots"][0]["status"] == "ready"
        assert status_after["snapshots"][0]["snapshot_key"] == snap_key

        # Without a matching in_flight DM delivery with pinned recipient, `feishu:@me` MUST be denied
        with pytest.raises(HTTPException) as exc_unpinned:
            await ccs.download_verified_chart_snapshot(
                snapshot_key=snap_key,
                run_id=REPORT_RUN_ID,
                target_address="feishu:@me",
            )
        assert exc_unpinned.value.status_code == 403
        assert exc_unpinned.value.detail["code"] == "snapshot_recipient_denied"

        # Once gateway claims the in_flight DM delivery with pinned recipient, `feishu:@me` downloads PNG
        shared_db.deliveries.append(
            {
                "delivery_key": f"charts:{REPORT_RUN_ID}",
                "kind": "fallback",
                "user_id": USER_ID,
                "thread_id": THREAD_ID,
                "run_id": REPORT_RUN_ID,
                "platform": "feishu",
                "target_address": "feishu:@me",
                "status": "in_flight",
                "delivery_attempt": 1,
                "is_current": True,
                "dm_recipient_platform_user_id": "ou_alice",
            }
        )
        png_bytes, mime, filename = await ccs.download_verified_chart_snapshot(
            snapshot_key=snap_key,
            run_id=REPORT_RUN_ID,
            target_address="feishu:@me",
            delivery_key=f"charts:{REPORT_RUN_ID}",
            delivery_attempt=1,
        )
        assert png_bytes == VALID_PNG
        assert mime == "image/png"
        assert filename == "chart_layer-nvda-1.png"

    asyncio.run(_run())


def test_render_process_crash_leaves_pending_and_10min_cleanup_marks_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When render worker exits after layer commit, status stays pending and cleanup marks failed after 10 min."""
    _enable_channels_env(monkeypatch)
    shared_db = _SharedPostgresStore()
    shared_db.responses[RUN_ID] = {
        "thread_id": THREAD_ID,
        "owner_user_id": USER_ID,
        "turn_index": 1,
        "metadata": {},
    }
    shared_db.inbound_events.append(
        {
            "thread_id": THREAD_ID,
            "chat_type": "dm",
            "platform": "discord",
            "chat_address": "discord:@me",
        }
    )

    @asynccontextmanager
    async def _open_shared_conn(existing: Any = None):
        yield existing if existing is not None else shared_db.make_conn()

    monkeypatch.setattr(ccs, "get_db_connection", _open_shared_conn)

    ref = _sample_layer_ref("layer-crash-1")
    body = _sample_layer_body("layer-crash-1")

    async def _run() -> None:
        # Commit pending inside tx, then simulate worker process crashing (no render runs)
        t0 = datetime(2026, 11, 25, 10, 0, 0, tzinfo=UTC)
        monkeypatch.setattr(ccs, "_utc_now", lambda: t0)
        registered = await ccs.register_pending_chart_snapshots_in_tx(
            shared_db.make_conn(),
            thread_id=THREAD_ID,
            run_id=RUN_ID,
            user_id=USER_ID,
            bodies=[(ref, body)],
            command_id="cmd-crash-1",
        )
        assert len(registered) == 1
        assert registered[0]["status"] == "pending"

        # At +5 minutes: cleanup must NOT expire it yet
        expired_early = await ccs.expire_stale_pending_chart_snapshots(
            stale_after_seconds=600,
            now=t0 + timedelta(minutes=5),
        )
        assert expired_early == 0
        st_5m = await ccs.get_run_chart_snapshots_status(run_id=RUN_ID, thread_id=THREAD_ID)
        assert st_5m["has_pending"] is True
        assert st_5m["snapshots"][0]["status"] == "pending"

        # At +10 minutes 1 second: cleanup marks it failed
        expired_late = await ccs.expire_stale_pending_chart_snapshots(
            stale_after_seconds=600,
            now=t0 + timedelta(minutes=10, seconds=1),
        )
        assert expired_late == 1
        st_10m = await ccs.get_run_chart_snapshots_status(run_id=RUN_ID, thread_id=THREAD_ID)
        assert st_10m["has_pending"] is False
        assert st_10m["snapshots"][0]["status"] == "failed"
        assert st_10m["snapshots"][0]["error"] == "stale_pending_timeout"

    asyncio.run(_run())


@pytest.mark.pack("finance")
def test_sync_publish_and_settle_survive_render_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Snapshot scheduling or render failures never break layers._publish or commands.settle."""
    _enable_channels_env(monkeypatch)
    shared_db = _SharedPostgresStore()
    shared_db.responses[RUN_ID] = {
        "thread_id": THREAD_ID,
        "owner_user_id": USER_ID,
        "turn_index": 1,
        "metadata": {},
    }
    shared_db.inbound_events.append(
        {"thread_id": THREAD_ID, "chat_type": "dm", "platform": "feishu", "chat_address": "feishu:@me"}
    )

    @asynccontextmanager
    async def _open_shared_conn(existing: Any = None):
        yield existing if existing is not None else shared_db.make_conn()

    monkeypatch.setattr("src.server.database.pool.get_db_connection", _open_shared_conn)
    monkeypatch.setattr(ccs, "get_db_connection", _open_shared_conn)
    monkeypatch.setattr(
        "src.packs.finance.database.chart_annotation.insert_layers",
        create_autospec(
            __import__("src.packs.finance.database.chart_annotation", fromlist=["insert_layers"]).insert_layers,
            return_value=None,
        ),
    )
    monkeypatch.setattr(
        ccs,
        "schedule_chart_snapshots_render",
        create_autospec(
            ccs.schedule_chart_snapshots_render,
            side_effect=RuntimeError("render scheduler boom"),
        ),
    )

    layer_line = json.dumps(
        {
            "version": 1,
            "id": "layer-sync-1",
            "symbol": "NVDA",
            "timeframe": "1day",
            "title": "Sync layer",
            "levels": [{"price": 120.0, "title": "S1"}],
        }
    )
    published = asyncio.run(
        chart_layers_mod._publish(
            Outbox(lines=(layer_line,)),
            WORKSPACE_ID,
            thread_id=THREAD_ID,
            run_id=RUN_ID,
            user_id=USER_ID,
        )
    )
    assert len(published.layers) == 1
    assert published.layers[0]["layer_id"] == "layer-sync-1"
    # Pending row committed in the same transaction even though background schedule threw
    assert shared_db.responses[RUN_ID]["metadata"]["chart_snapshots"][0]["status"] == "pending"

    # Also verify settle.py survives schedule_chart_snapshots_render error
    monkeypatch.setattr(
        cr_db,
        "finalize",
        create_autospec(
            cr_db.finalize,
            return_value={
                "command_id": "cmd-err-1",
                "conversation_thread_id": THREAD_ID,
                "run_id": RUN_ID,
                "user_id": USER_ID,
                "outbox_layers": [published.layers[0]],
                "_pending_chart_snapshots": [{"layer_id": "layer-sync-1", "status": "pending"}],
            },
        ),
    )
    monkeypatch.setattr(
        cmd_settle.jobs,
        "read_job_end",
        create_autospec(
            cmd_settle.jobs.read_job_end,
            return_value=(None, Outbox(lines=(layer_line,))),
        ),
    )
    monkeypatch.setattr(
        cmd_settle.jobs,
        "discard_jobs",
        create_autospec(cmd_settle.jobs.discard_jobs, return_value=None),
    )
    monkeypatch.setattr(
        cmd_settle,
        "mirror_after_end",
        create_autospec(cmd_settle.mirror_after_end, return_value=None),
    )
    monkeypatch.setattr(
        cmd_settle,
        "_settle_thread_execution_if_idle",
        create_autospec(cmd_settle._settle_thread_execution_if_idle, return_value=None),
    )
    row = {
        "command_id": "cmd-err-1",
        "conversation_thread_id": THREAD_ID,
        "workspace_id": WORKSPACE_ID,
        "computer_id": "44444444-4444-4444-8444-444444444444",
        "job_ref": {
            "command_id": "cmd-err-1",
            "state_dir": "/r/.system/jobs/cmd-err-1",
            "log_path": "/r/w/cmd-err-1.log",
            "trace_path": "/r/.system/trace/cmd-err-1.jsonl",
            "log_relpath": "w/cmd-err-1.log",
        },
    }
    runtime = create_autospec(SandboxRuntime, instance=True)
    state = JobState(found=True, exit_code=0, vanished=False, tail="")
    ended = asyncio.run(
        cmd_settle.settle(
            row,
            cr_db.Outcome("completed", exit_code=0, up=False),
            state,
            runtime,
            None,
        )
    )
    assert ended is not None
    assert ended["command_id"] == "cmd-err-1"
    assert ccs.schedule_chart_snapshots_render.call_count == 2


# ---------------------------------------------------------------------------
# 2. Lead Decision #2: Two-tier Core tests (default off vs explicit enabled + MinIO)
# ---------------------------------------------------------------------------


def test_core_profile_default_keeps_snapshot_routes_and_gates_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core Tier 1: under default DALTON_PROFILE=core, snapshot routes return 404 and gates stay off."""
    for var in (
        "DALTON_CAP_CHANNEL_GATEWAY",
        "DALTON_CAP_CHANNEL_FEISHU",
        "DALTON_CAP_CHANNEL_DISCORD",
        "DALTON_CAP_CHANNEL_WEIXIN",
        "CHANNEL_GATEWAY_URL",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("APP_ENV", "core")
    monkeypatch.setenv("DALTON_ENABLED", "true")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)

    app = FastAPI()
    app.include_router(ch_router_mod.channels_router, prefix="/api/v1/dalton")
    client = TestClient(app)
    headers = {"X-Service-Token": SERVICE_TOKEN}

    r_status = client.get(
        f"/api/v1/dalton/channels/internal/snapshots/status?run_id={RUN_ID}&thread_id={THREAD_ID}",
        headers=headers,
    )
    assert r_status.status_code == 404

    snap_key = css.build_snapshot_key(THREAD_ID, VALID_SHA256, "layer-core-off")
    r_dl = client.get(
        f"/api/v1/dalton/channels/internal/snapshots/{snap_key}"
        f"?run_id={RUN_ID}&target_address=feishu%3A%40me",
        headers=headers,
    )
    assert r_dl.status_code == 404

    # Runtime registration and cleanup gates are no-ops when CHANNEL_GATEWAY is off
    shared_db = _SharedPostgresStore()
    registered = asyncio.run(
        ccs.register_pending_chart_snapshots_in_tx(
            shared_db.make_conn(),
            thread_id=THREAD_ID,
            run_id=RUN_ID,
            user_id=USER_ID,
            bodies=[(_sample_layer_ref(), _sample_layer_body())],
        )
    )
    assert registered == []
    expired = asyncio.run(ccs.expire_stale_pending_chart_snapshots(conn=shared_db.make_conn()))
    assert expired == 0


def test_core_profile_explicit_channel_enabled_delivers_dm_png_via_minio_chat_upload_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core Tier 2: DALTON_PROFILE=core with explicit CHANNEL_GATEWAY + CHANNEL_FEISHU and
    DALTON_CHAT_UPLOAD_STORAGE_* (MinIO) completes DM chart PNG upload + authenticated download."""
    _enable_channels_env(monkeypatch, profile="core")
    # Configure dedicated Core MinIO env vars (and ensure ASR fallback env vars are absent)
    for asr_var in (
        "DALTON_ASR_STORAGE_ENDPOINT_URL",
        "DALTON_ASR_STORAGE_BUCKET_NAME",
        "DALTON_ASR_STORAGE_ACCESS_KEY_ID",
        "DALTON_ASR_STORAGE_SECRET_ACCESS_KEY",
    ):
        monkeypatch.delenv(asr_var, raising=False)
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME", "chat-uploads")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_ACCESS_KEY_ID", "minioadmin")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_SECRET_ACCESS_KEY", "minioadmin")
    cus._reset_clients_for_test()

    s3_store: dict[tuple[str, str], bytes] = {}
    s3_client = _make_autospec_s3_client(s3_store)
    monkeypatch.setattr(cus, "_build_client", lambda *_a, **_kw: s3_client)

    assert css.is_snapshot_storage_configured() is True

    shared_db = _SharedPostgresStore()
    shared_db.responses[RUN_ID] = {
        "thread_id": THREAD_ID,
        "owner_user_id": USER_ID,
        "turn_index": 1,
        "metadata": {},
    }
    shared_db.inbound_events.append(
        {"thread_id": THREAD_ID, "chat_type": "dm", "platform": "feishu", "chat_address": "feishu:@me"}
    )
    shared_db.identities[(USER_ID, "feishu")] = {
        "user_id": USER_ID,
        "platform": "feishu",
        "platform_user_id": "ou_core_alice",
    }

    @asynccontextmanager
    async def _open_shared_conn(existing: Any = None):
        yield existing if existing is not None else shared_db.make_conn()

    monkeypatch.setattr(ccs, "get_db_connection", _open_shared_conn)
    monkeypatch.setattr(
        cg_db,
        "check_team_member_status_live",
        create_autospec(cg_db.check_team_member_status_live, return_value="active"),
    )

    ref = _sample_layer_ref("layer-core-minio")
    body = _sample_layer_body("layer-core-minio")

    async def _fake_prefetch(**_kw: Any) -> dict[str, Any]:
        return {"symbol": "NVDA", "timezone": "America/New_York", "source": "yfinance", "currency": "USD", "data": []}

    async def _fake_render(*, out_path: str, **_kw: Any) -> Any:
        await asyncio.to_thread(Path(out_path).write_bytes, VALID_PNG)
        return SimpleNamespace(size=(1200, 720))

    @asynccontextmanager
    async def _fake_slot(**_kw: Any):
        yield 0

    async def _produce() -> str:
        pending = await ccs.register_pending_chart_snapshots_in_tx(
            shared_db.make_conn(),
            thread_id=THREAD_ID,
            run_id=RUN_ID,
            user_id=USER_ID,
            bodies=[(ref, body)],
        )
        assert len(pending) == 1
        res = await ccs.render_and_store_chart_snapshot(
            thread_id=THREAD_ID,
            run_id=RUN_ID,
            user_id=USER_ID,
            ref=ref,
            layer_body=body,
            prefetch_fn=_fake_prefetch,
            render_fn=_fake_render,
            slot_ctx_fn=_fake_slot,
        )
        assert res["status"] == "ready"
        return str(res["snapshot_key"])

    snap_key = asyncio.run(_produce())
    assert ("chat-uploads", snap_key) in s3_store

    # Serve via real FastAPI router under Core profile with CHANNEL_FEISHU enabled
    app = FastAPI()
    app.include_router(ch_router_mod.channels_router, prefix="/api/v1/dalton")
    client = TestClient(app)
    r = client.get(
        f"/api/v1/dalton/channels/internal/snapshots/{snap_key}"
        f"?run_id={RUN_ID}&target_address=feishu%3Auser%3Aou_core_alice",
        headers={"X-Service-Token": SERVICE_TOKEN},
    )
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    assert r.content == VALID_PNG

    # Turning off CHANNEL_FEISHU specifically returns 404 even while CHANNEL_GATEWAY stays on
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "false")
    r_sub_off = client.get(
        f"/api/v1/dalton/channels/internal/snapshots/{snap_key}"
        f"?run_id={RUN_ID}&target_address=feishu%3Auser%3Aou_core_alice",
        headers={"X-Service-Token": SERVICE_TOKEN},
    )
    assert r_sub_off.status_code == 404


# ---------------------------------------------------------------------------
# 3. Main-loop OHLCV prefetch + pure in-memory sync closure + Postgres advisory lock
# ---------------------------------------------------------------------------


def test_main_loop_ohlcv_prefetch_and_sync_closure_in_worker_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DailyCacheService / IntradayCacheService are called on main loop with owner user_id,
    and backend_market_bars_tool runs synchronously on a background thread with zero loop access."""

    @dataclass
    class _CacheResult:
        data: list[dict[str, Any]]
        header: dict[str, Any]
        error: str | None = None

    daily_svc = create_autospec(DailyCacheService, instance=True)
    daily_svc.get_stock_daily.return_value = _CacheResult(
        data=[
            {"time": 1763510400000, "open": 118.0, "high": 122.0, "low": 117.5, "close": 121.0, "volume": 500000},
            {"time": 1763596800000, "open": 121.0, "high": 126.0, "low": 120.5, "close": 125.0, "volume": 650000},
        ],
        header={"publisher": "yfinance"},
    )
    intraday_svc = create_autospec(IntradayCacheService, instance=True)
    intraday_svc.get_stock_intraday.return_value = _CacheResult(
        data=[
            {"time": 1763560200000, "open": 121.0, "high": 122.0, "low": 120.0, "close": 121.5, "volume": 12000},
        ],
        header={"publisher": "fmp"},
    )

    monkeypatch.setattr(DailyCacheService, "get_instance", classmethod(lambda cls: daily_svc))
    monkeypatch.setattr(IntradayCacheService, "get_instance", classmethod(lambda cls: intraday_svc))

    prefetched_daily = asyncio.run(
        ccs.prefetch_market_bars_for_layer(
            symbol="NVDA",
            timeframe="1day",
            user_id="user-owner-42",
            layer_body=_sample_layer_body(),
        )
    )
    daily_svc.get_stock_daily.assert_awaited_once()
    assert daily_svc.get_stock_daily.call_args.kwargs["user_id"] == "user-owner-42"

    tool = ccs.make_backend_market_bars_tool(prefetched_daily)
    thread_box: dict[str, Any] = {}

    def _worker() -> None:
        thread_box["res"] = tool(
            symbol="NVDA",
            interval="1day",
            start_date="2025-11-19",
            end_date="2025-11-20",
        )

    t = threading.Thread(target=_worker)
    t.start()
    t.join(timeout=5)
    assert not t.is_alive()
    assert len(thread_box["res"]["data"]) == 2
    assert thread_box["res"]["source"] == "yfinance"

    prefetched_intra = asyncio.run(
        ccs.prefetch_market_bars_for_layer(
            symbol="NVDA",
            timeframe="1hour",
            user_id="user-owner-42",
            layer_body=_sample_layer_body(),
        )
    )
    intraday_svc.get_stock_intraday.assert_awaited_once()
    assert intraday_svc.get_stock_intraday.call_args.kwargs["user_id"] == "user-owner-42"
    assert len(prefetched_intra["data"]) == 1


def test_postgres_advisory_lock_caps_multi_worker_concurrency() -> None:
    """Deployment-wide Postgres advisory lock caps concurrent Chromium renders at max_concurrency=2,
    while default local_concurrency=1 prevents a single process from hoarding both global slots."""
    shared_db = _SharedPostgresStore()

    @asynccontextmanager
    async def _conn_factory():
        yield shared_db.make_conn()

    async def _run() -> None:
        # 1. Single process (default local_concurrency=1) holds at most 1 Postgres advisory slot
        async with css.acquire_snapshot_render_slot(
            timeout_s=0.3,
            max_concurrency=2,
            poll_interval_s=0.02,
            conn_factory=_conn_factory,
        ) as local_slot0:
            assert local_slot0 == 0
            assert len(shared_db.advisory_locks) == 1
            # A second concurrent call in the SAME process waits on the local semaphore (cap 1)
            with pytest.raises(css.SnapshotRenderSlotTimeoutError):
                async with css.acquire_snapshot_render_slot(
                    timeout_s=0.08,
                    max_concurrency=2,
                    poll_interval_s=0.02,
                    conn_factory=_conn_factory,
                ):
                    pass
            # Meanwhile, a SECOND worker process (simulated via local_concurrency=2) acquires slot 1!
            async with css.acquire_snapshot_render_slot(
                timeout_s=0.3,
                max_concurrency=2,
                local_concurrency=2,
                poll_interval_s=0.02,
                conn_factory=_conn_factory,
            ) as other_proc_slot1:
                assert other_proc_slot1 == 1
                assert len(shared_db.advisory_locks) == 2
                # A 3rd concurrent worker times out on the deployment-wide Postgres advisory cap
                with pytest.raises(css.SnapshotRenderSlotTimeoutError):
                    async with css.acquire_snapshot_render_slot(
                        timeout_s=0.08,
                        max_concurrency=2,
                        local_concurrency=3,
                        poll_interval_s=0.02,
                        conn_factory=_conn_factory,
                    ):
                        pass
        # After release, advisory locks are cleared and a subsequent worker acquires slot 0
        assert shared_db.advisory_locks == set()
        async with css.acquire_snapshot_render_slot(
            timeout_s=0.3,
            max_concurrency=2,
            poll_interval_s=0.02,
            conn_factory=_conn_factory,
        ) as slot_next:
            assert slot_next == 0

    asyncio.run(_run())


def test_headless_chart_render_routes_only_host_and_aborts_external_requests(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """_render_chart_in_headless_browser uses gated_context, serves only HOST api/assets, and aborts external URLs."""
    from playwright.async_api import (
        Browser,
        BrowserContext,
        JSHandle,
        Locator,
        Page,
        Request,
        Route,
    )

    from src.server.services import headless_browser as hb

    render_dir = tmp_path / "render"
    render_dir.mkdir()
    entry_file = render_dir / ck_renderer.ENTRY
    entry_file.write_text("<html>chart</html>", encoding="utf-8")
    monkeypatch.setenv("CHARTKIT_RENDER_DIR", str(render_dir))

    captured_handlers: list[Any] = []
    browser = create_autospec(Browser, instance=True)
    context = create_autospec(BrowserContext, instance=True)
    page = create_autospec(Page, instance=True)
    loading_loc = create_autospec(Locator, instance=True)
    loading_loc.count.return_value = 0
    region_loc = create_autospec(Locator, instance=True)
    region_loc.first = region_loc
    region_loc.bounding_box.return_value = {"width": 1200, "height": 720}

    ready_handle = create_autospec(JSHandle, instance=True)
    ready_handle.json_value.return_value = {"ok": True}

    async def _capture_route(_pattern: str, handler: Any) -> None:
        captured_handlers.append(handler)

    context.route.side_effect = _capture_route
    context.new_page.return_value = page
    browser.new_context.return_value = context

    def _page_locator(selector: str, **_kw: Any) -> Any:
        if selector == ".chart-loading":
            return loading_loc
        return region_loc

    page.locator.side_effect = _page_locator
    page.wait_for_function.return_value = ready_handle
    page.evaluate.side_effect = ["ok", {"frame": 2, "layers": [{"id": "layer-nvda-1"}]}, {"from": 1, "to": 2}]

    gate_answer_spy = create_autospec(hb.RequestGate.answer)
    monkeypatch.setattr(hb.RequestGate, "answer", gate_answer_spy)

    @asynccontextmanager
    async def _use_browser_impl(launch_timeout_s: float | None = None):
        _ = launch_timeout_s
        yield browser

    monkeypatch.setattr(
        hb,
        "use_browser",
        create_autospec(hb.use_browser, side_effect=_use_browser_impl),
    )

    out_png = tmp_path / "out.png"

    async def _write_png(*, path: str | None = None, **_kw: Any) -> bytes:
        assert path == str(out_png)
        Path(path).write_bytes(VALID_PNG)
        return VALID_PNG

    region_loc.screenshot.side_effect = _write_png

    job = ccs._build_snapshot_job(
        ref=_sample_layer_ref("layer-nvda-1"),
        layer_body=_sample_layer_body("layer-nvda-1"),
        out_path=str(out_png),
        prefetched={
            "symbol": "NVDA",
            "timezone": "America/New_York",
            "source": "cache",
            "currency": "USD",
            "data": [
                {
                    "date": "2026-11-20",
                    "open": 120.0,
                    "high": 125.0,
                    "low": 119.0,
                    "close": 124.0,
                    "volume": 1000000.0,
                }
            ],
        },
    )

    async def _run() -> Any:
        rendered = await ccs._render_chart_in_headless_browser(job, timeout_s=5.0)
        assert len(captured_handlers) == 1
        handler = captured_handlers[0]

        # 1. Non-HOST external request MUST be aborted and never reach RequestGate.answer
        ext_route = create_autospec(Route, instance=True)
        ext_req = create_autospec(Request, instance=True)
        ext_req.url = "https://example.com/tracker.js"
        ext_req.method = "GET"
        await handler(ext_route, ext_req)
        ext_route.abort.assert_awaited_once()
        ext_route.fulfill.assert_not_awaited()
        gate_answer_spy.assert_not_awaited()

        # 2. Metadata/loopback IP request MUST also be aborted
        meta_route = create_autospec(Route, instance=True)
        meta_req = create_autospec(Request, instance=True)
        meta_req.url = "http://169.254.169.254/latest/meta-data/"
        meta_req.method = "GET"
        await handler(meta_route, meta_req)
        meta_route.abort.assert_awaited_once()
        gate_answer_spy.assert_not_awaited()

        # 3. HOST /api/... request returns in-memory prefetched annotation JSON via ck_renderer.api
        api_route = create_autospec(Route, instance=True)
        api_req = create_autospec(Request, instance=True)
        api_req.url = f"{ck_renderer.ORIGIN}/api/v1/workspaces/{ck_renderer.WORKSPACE_ID}/chart-annotations?symbol=NVDA"
        api_req.method = "GET"
        await handler(api_route, api_req)
        api_route.fulfill.assert_awaited_once()
        api_kwargs = api_route.fulfill.await_args.kwargs
        assert api_kwargs["status"] == 200
        assert api_kwargs["content_type"] == "application/json"
        payload = json.loads(api_kwargs["body"])
        assert payload["charts"][0]["layers"][0]["layer_id"] == "layer-nvda-1"

        # 4. HOST static file is fulfilled from resolved render directory
        asset_route = create_autospec(Route, instance=True)
        asset_req = create_autospec(Request, instance=True)
        asset_req.url = f"{ck_renderer.ORIGIN}/{ck_renderer.ENTRY}"
        asset_req.method = "GET"
        await handler(asset_route, asset_req)
        asset_route.fulfill.assert_awaited_once_with(path=str(entry_file.resolve()))

        # 5. Path traversal on HOST is denied with 404
        trav_route = create_autospec(Route, instance=True)
        trav_req = create_autospec(Request, instance=True)
        trav_req.url = f"{ck_renderer.ORIGIN}/../outside.txt"
        trav_req.method = "GET"
        await handler(trav_route, trav_req)
        trav_route.fulfill.assert_awaited_once_with(status=404, body="")
        return rendered

    rendered = asyncio.run(_run())
    assert rendered.size == (1200, 720)
    assert out_png.read_bytes() == VALID_PNG
    assert browser.new_context.await_args.kwargs["service_workers"] == "block"
    context.close.assert_awaited_once()
    browser.close.assert_not_awaited()


def test_headless_chart_render_times_out_when_context_creation_or_routing_hangs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Deadline covers browser.new_context() and context.route() setup, not just post-context page work."""
    from playwright.async_api import Browser, BrowserContext

    from src.server.services import headless_browser as hb

    render_dir = tmp_path / "render"
    render_dir.mkdir()
    (render_dir / ck_renderer.ENTRY).write_text("<html>chart</html>", encoding="utf-8")
    monkeypatch.setenv("CHARTKIT_RENDER_DIR", str(render_dir))

    job = ccs._build_snapshot_job(
        ref=_sample_layer_ref("layer-ctx-timeout"),
        layer_body=_sample_layer_body("layer-ctx-timeout"),
        out_path=str(tmp_path / "out.png"),
        prefetched={"symbol": "NVDA", "timezone": "America/New_York", "data": []},
    )

    orig_use_browser = hb.use_browser

    async def _run_hang_new_context() -> None:
        browser = create_autospec(Browser, instance=True)

        async def _hang_new_context(**_kw: Any) -> Any:
            await asyncio.sleep(5.0)

        browser.new_context.side_effect = _hang_new_context

        @asynccontextmanager
        async def _use_browser_impl(launch_timeout_s: float | None = None):
            _ = launch_timeout_s
            yield browser

        monkeypatch.setattr(
            hb,
            "use_browser",
            create_autospec(orig_use_browser, side_effect=_use_browser_impl),
        )

        t0 = time.monotonic()
        with pytest.raises(ck_renderer.SnapshotUnavailable, match="did not finish drawing"):
            await ccs._render_chart_in_headless_browser(job, timeout_s=0.08)
        assert time.monotonic() - t0 < 2.0
        browser.close.assert_not_awaited()

    async def _run_hang_route_install() -> None:
        browser = create_autospec(Browser, instance=True)
        context = create_autospec(BrowserContext, instance=True)

        async def _hang_route(_pattern: str, _handler: Any) -> None:
            await asyncio.sleep(5.0)

        context.route.side_effect = _hang_route
        browser.new_context.return_value = context

        @asynccontextmanager
        async def _use_browser_impl(launch_timeout_s: float | None = None):
            _ = launch_timeout_s
            yield browser

        monkeypatch.setattr(
            hb,
            "use_browser",
            create_autospec(orig_use_browser, side_effect=_use_browser_impl),
        )

        t0 = time.monotonic()
        with pytest.raises(ck_renderer.SnapshotUnavailable, match="did not finish drawing"):
            await ccs._render_chart_in_headless_browser(job, timeout_s=0.08)
        assert time.monotonic() - t0 < 2.0
        context.close.assert_awaited_once()
        browser.close.assert_not_awaited()

    asyncio.run(_run_hang_new_context())
    asyncio.run(_run_hang_route_install())


def test_headless_chart_render_api_runs_in_thread_and_serializes_concurrent_calls(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """/api/... route calls ck_renderer.api via asyncio.to_thread and serializes concurrent requests per render."""
    from chartkit._view import Frame
    from playwright.async_api import (
        Browser,
        BrowserContext,
        JSHandle,
        Locator,
        Page,
        Request,
        Route,
    )

    from src.server.services import headless_browser as hb

    render_dir = tmp_path / "render"
    render_dir.mkdir()
    (render_dir / ck_renderer.ENTRY).write_text("<html>chart</html>", encoding="utf-8")
    monkeypatch.setenv("CHARTKIT_RENDER_DIR", str(render_dir))

    captured_handlers: list[Any] = []
    browser = create_autospec(Browser, instance=True)
    context = create_autospec(BrowserContext, instance=True)
    page = create_autospec(Page, instance=True)
    loading_loc = create_autospec(Locator, instance=True)
    loading_loc.count.return_value = 0
    region_loc = create_autospec(Locator, instance=True)
    region_loc.first = region_loc
    region_loc.bounding_box.return_value = {"width": 1200, "height": 720}
    ready_handle = create_autospec(JSHandle, instance=True)
    ready_handle.json_value.return_value = {"ok": True}

    async def _capture_route(_pattern: str, handler: Any) -> None:
        captured_handlers.append(handler)

    context.route.side_effect = _capture_route
    context.new_page.return_value = page
    browser.new_context.return_value = context
    page.locator.side_effect = lambda sel, **_kw: loading_loc if sel == ".chart-loading" else region_loc
    page.wait_for_function.return_value = ready_handle
    page.evaluate.side_effect = ["ok", {"frame": 1, "layers": []}, {"from": 1, "to": 2}]

    @asynccontextmanager
    async def _use_browser_impl(launch_timeout_s: float | None = None):
        _ = launch_timeout_s
        yield browser

    monkeypatch.setattr(
        hb,
        "use_browser",
        create_autospec(hb.use_browser, side_effect=_use_browser_impl),
    )

    state_lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0
    worker_threads: list[int] = []
    events: list[str] = []

    def _slow_api(job: Any, path: str, query: dict, unanswered: list[str]) -> tuple[int, dict]:
        nonlocal in_flight, max_in_flight
        _ = (job, unanswered)
        tag = (query.get("tag") or ["?"])[0]
        with state_lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            worker_threads.append(threading.get_ident())
            events.append(f"start:{tag}")
        try:
            time.sleep(0.05)
            return 200, {"tag": tag, "path": path}
        finally:
            with state_lock:
                events.append(f"end:{tag}")
                in_flight -= 1

    monkeypatch.setattr(ck_renderer, "api", create_autospec(ck_renderer.api, side_effect=_slow_api))

    job = ccs._build_snapshot_job(
        ref=_sample_layer_ref("layer-api-serial"),
        layer_body=_sample_layer_body("layer-api-serial"),
        out_path=str(tmp_path / "out.png"),
        prefetched={"symbol": "NVDA", "timezone": "America/New_York", "data": []},
    )

    async def _run() -> None:
        loop_thread_id = threading.get_ident()
        await ccs._render_chart_in_headless_browser(job, timeout_s=5.0)
        assert len(captured_handlers) == 1
        handler = captured_handlers[0]

        r1, req1 = create_autospec(Route, instance=True), create_autospec(Request, instance=True)
        req1.url = f"{ck_renderer.ORIGIN}/api/v1/market-data/daily?tag=1"
        req1.method = "GET"
        r2, req2 = create_autospec(Route, instance=True), create_autospec(Request, instance=True)
        req2.url = f"{ck_renderer.ORIGIN}/api/v1/market-data/daily?tag=2"
        req2.method = "GET"

        await asyncio.gather(handler(r1, req1), handler(r2, req2))

        assert len(worker_threads) == 2
        assert all(tid != loop_thread_id for tid in worker_threads)
        assert max_in_flight == 1
        assert events in (
            ["start:1", "end:1", "start:2", "end:2"],
            ["start:2", "end:2", "start:1", "end:1"],
        )
        assert json.loads(r1.fulfill.await_args.kwargs["body"])["tag"] == "1"
        assert json.loads(r2.fulfill.await_args.kwargs["body"])["tag"] == "2"

        # Non-layer frames fail explicitly with SnapshotUnavailable (no duplicated preset rules)
        non_layer_job = SimpleNamespace(frame=Frame(kind="preset", preset="1M"))
        with pytest.raises(ck_renderer.SnapshotUnavailable, match="unsupported chart snapshot frame kind"):
            await ccs._apply_chart_frame_async(page, non_layer_job, deadline=time.monotonic() + 1.0)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Snapshot key validation & DM-only download security boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_key",
    [
        f"channel-snapshots/{THREAD_ID}/../secret/chart_a.png",
        f"channel-snapshots/{THREAD_ID}/%2e%2e/chart_a.png",
        f"channel-snapshots/{THREAD_ID}/0123456789abcdef/chart_../a.png",
        "channel-snapshots/NOT-A-UUID/0123456789abcdef/chart_a.png",
        f"channel-snapshots/{THREAD_ID}/0123456789abcdef/chart_a.jpg",
        f"chat-uploads/{THREAD_ID}/0123456789abcdef/chart_a.png",
        f"channel-snapshots/{THREAD_ID}/0123456789abcdef/chart_a.png\x00",
        f" channel-snapshots/{THREAD_ID}/0123456789abcdef/chart_a.png",
    ],
)
def test_snapshot_key_strict_regex_rejects_traversal_and_bypass(bad_key: str) -> None:
    assert css.parse_snapshot_key(bad_key) is None


def test_download_verified_chart_snapshot_security_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enforces DM-only target, owner binding, thread match, outbound guard, and sha256 integrity."""
    _enable_channels_env(monkeypatch)
    shared_db = _SharedPostgresStore()
    snap_key = css.build_snapshot_key(THREAD_ID, VALID_SHA256, "layer-sec-1")
    shared_db.responses[RUN_ID] = {
        "thread_id": THREAD_ID,
        "owner_user_id": USER_ID,
        "turn_index": 1,
        "metadata": {
            "chart_snapshots": [
                {
                    "artifact_type": "chart_layer",
                    "status": "ready",
                    "workspace_id": WORKSPACE_ID,
                    "chart_id": "NVDA:1day",
                    "layer_id": "layer-sec-1",
                    "title": "Security test",
                    "snapshot_key": snap_key,
                    "sha256": VALID_SHA256,
                    "size_bytes": len(VALID_PNG),
                    "width": 1200,
                    "height": 720,
                }
            ]
        },
    }
    shared_db.identities[(USER_ID, "feishu")] = {
        "user_id": USER_ID,
        "platform": "feishu",
        "platform_user_id": "ou_alice",
    }
    shared_db.identities[(USER_ID, "discord")] = {
        "user_id": USER_ID,
        "platform": "discord",
        "platform_user_id": "100001",
    }
    shared_db.weixin_accounts[USER_ID] = {
        "account_id": "55555555-5555-4555-8555-555555555555",
        "user_id": USER_ID,
        "ilink_user_id": "wx_alice",
        "bot_generation": 1,
        "status": "active",
    }

    async def _fake_verify_epoch(
        _cur: Any,
        gateway_epoch: int | None,
        *,
        required: bool = False,
        platform: str | None = None,
        **_kw: Any,
    ) -> int | None:
        if (required or platform == "weixin") and gateway_epoch is None:
            raise wx_db.StaleGatewayEpochError("Missing X-Gateway-Epoch")
        if gateway_epoch is not None and int(gateway_epoch) != 7:
            raise wx_db.StaleGatewayEpochError("Stale X-Gateway-Epoch")
        return gateway_epoch

    @asynccontextmanager
    async def _open_shared_conn(existing: Any = None):
        yield existing if existing is not None else shared_db.make_conn()

    monkeypatch.setattr(ccs, "get_db_connection", _open_shared_conn)
    monkeypatch.setattr(wx_db, "verify_gateway_epoch_in_tx", _fake_verify_epoch)
    monkeypatch.setattr(
        cg_db,
        "check_team_member_status_live",
        create_autospec(cg_db.check_team_member_status_live, return_value="active"),
    )
    monkeypatch.setattr(
        cg_db,
        "get_user_tier",
        create_autospec(cg_db.get_user_tier, return_value="internal"),
    )

    # 1. Group chat targets refused with 403 snapshot_dm_only
    for grp_target in ("feishu:oc_group_123", "discord:111/222"):
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(
                ccs.download_verified_chart_snapshot(
                    snapshot_key=snap_key,
                    run_id=RUN_ID,
                    target_address=grp_target,
                    get_bytes_fn=lambda _k: VALID_PNG,
                )
            )
        assert exc_info.value.status_code == 403
        assert exc_info.value.detail["code"] == "snapshot_dm_only"

    # 2. Wrong DM recipient (not thread owner's active binding) refused with 403
    for wrong_dm, ep in (
        ("feishu:user:ou_bob", None),
        ("discord:user:999999", None),
        ("weixin:dm:wx_bob", 7),
    ):
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(
                ccs.download_verified_chart_snapshot(
                    snapshot_key=snap_key,
                    run_id=RUN_ID,
                    target_address=wrong_dm,
                    gateway_epoch=ep,
                    get_bytes_fn=lambda _k: VALID_PNG,
                )
            )
        assert exc_info.value.status_code == 403
        assert exc_info.value.detail["code"] == "snapshot_recipient_denied"

    # 2b. Weixin download without X-Gateway-Epoch is rejected with 409 stale_gateway_epoch
    with pytest.raises(wx_db.StaleGatewayEpochError):
        asyncio.run(
            ccs.download_verified_chart_snapshot(
                snapshot_key=snap_key,
                run_id=RUN_ID,
                target_address="weixin:dm:wx_alice",
                gateway_epoch=None,
                get_bytes_fn=lambda _k: VALID_PNG,
            )
        )

    # 2c. Weixin inactive account NEVER falls back to legacy dalton_channel_identities
    shared_db.identities[(USER_ID, "weixin")] = {
        "user_id": USER_ID,
        "platform": "weixin",
        "platform_user_id": "wx_alice",
    }
    shared_db.weixin_accounts[USER_ID]["status"] = "expired"
    with pytest.raises(HTTPException) as exc_wx_inactive:
        asyncio.run(
            ccs.download_verified_chart_snapshot(
                snapshot_key=snap_key,
                run_id=RUN_ID,
                target_address="weixin:dm:wx_alice",
                gateway_epoch=7,
                get_bytes_fn=lambda _k: VALID_PNG,
            )
        )
    assert exc_wx_inactive.value.status_code == 403
    assert exc_wx_inactive.value.detail["code"] == "snapshot_recipient_denied"
    shared_db.weixin_accounts[USER_ID]["status"] = "active"

    # 3. Mismatched thread_id in snapshot_key refused with 403
    wrong_thread_key = css.build_snapshot_key(OTHER_THREAD_ID, VALID_SHA256, "layer-sec-1")
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            ccs.download_verified_chart_snapshot(
                snapshot_key=wrong_thread_key,
                run_id=RUN_ID,
                target_address="feishu:@me",
                get_bytes_fn=lambda _k: VALID_PNG,
            )
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["code"] == "snapshot_thread_mismatch"

    # 3b. Same thread but snapshot_key not registered on this run refused with 404
    unregistered_key = css.build_snapshot_key(THREAD_ID, VALID_SHA256, "layer-other-run")
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            ccs.download_verified_chart_snapshot(
                snapshot_key=unregistered_key,
                run_id=RUN_ID,
                target_address="feishu:user:ou_alice",
                get_bytes_fn=lambda _k: VALID_PNG,
            )
        )
    assert exc_info.value.status_code == 404
    assert exc_info.value.detail["code"] == "snapshot_not_found"

    # 3c. Traversal / encoding bypass keys refused with 400
    for bad_key in (
        f"channel-snapshots/{THREAD_ID}/../secret/chart_a.png",
        f"channel-snapshots/{THREAD_ID}/%2e%2e/chart_a.png",
    ):
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(
                ccs.download_verified_chart_snapshot(
                    snapshot_key=bad_key,
                    run_id=RUN_ID,
                    target_address="feishu:@me",
                    get_bytes_fn=lambda _k: VALID_PNG,
                )
            )
        assert exc_info.value.status_code == 400
        assert exc_info.value.detail["code"] == "invalid_snapshot_key"

    # 4. Outbound-blocked colleague run refused with 403
    shared_db.responses[RUN_ID]["metadata"][OUTBOUND_BLOCKED_METADATA_KEY] = True
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            ccs.download_verified_chart_snapshot(
                snapshot_key=snap_key,
                run_id=RUN_ID,
                target_address="feishu:@me",
                get_bytes_fn=lambda _k: VALID_PNG,
            )
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["code"] == "snapshot_outbound_blocked"
    shared_db.responses[RUN_ID]["metadata"][OUTBOUND_BLOCKED_METADATA_KEY] = False

    # 5. Tampered PNG bytes (sha256 mismatch) refused with 409
    tampered_png = VALID_PNG + b"\x00"
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            ccs.download_verified_chart_snapshot(
                snapshot_key=snap_key,
                run_id=RUN_ID,
                target_address="discord:user:100001",
                get_bytes_fn=lambda _k: tampered_png,
            )
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "snapshot_integrity_mismatch"

    # 6. Valid owner DM on Feishu, Discord, and Weixin all succeed
    for ok_dm, ep in (
        ("feishu:user:ou_alice", None),
        ("discord:user:100001", None),
        ("weixin:dm:wx_alice", 7),
    ):
        data, mime, fname = asyncio.run(
            ccs.download_verified_chart_snapshot(
                snapshot_key=snap_key,
                run_id=RUN_ID,
                target_address=ok_dm,
                gateway_epoch=ep,
                get_bytes_fn=lambda _k: VALID_PNG,
            )
        )
        assert data == VALID_PNG
        assert mime == "image/png"
        assert fname == "chart_layer-sec-1.png"


def test_resolve_chart_render_dir_prefers_env_with_package_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """_resolve_chart_render_dir prefers CHARTKIT_RENDER_DIR and falls back to chartkit.RENDER_DIR."""
    pkg_dir = tmp_path / "pkg_render"
    pkg_dir.mkdir()
    (pkg_dir / ck_renderer.ENTRY).write_text("<html>pkg</html>", encoding="utf-8")
    env_dir = tmp_path / "opt_chart_render"
    env_dir.mkdir()
    (env_dir / ck_renderer.ENTRY).write_text("<html>env</html>", encoding="utf-8")

    monkeypatch.setattr(ck_renderer, "RENDER_DIR", pkg_dir)
    monkeypatch.setenv("CHARTKIT_RENDER_DIR", str(env_dir))
    assert ccs._resolve_chart_render_dir() == env_dir

    # When CHARTKIT_RENDER_DIR lacks entry file or is unset, falls back to package RENDER_DIR
    empty_env_dir = tmp_path / "empty_dir"
    empty_env_dir.mkdir()
    monkeypatch.setenv("CHARTKIT_RENDER_DIR", str(empty_env_dir))
    assert ccs._resolve_chart_render_dir() == pkg_dir

    monkeypatch.setenv("CHARTKIT_RENDER_DIR", str(tmp_path / "missing_dir"))
    assert ccs._resolve_chart_render_dir() == pkg_dir

    monkeypatch.delenv("CHARTKIT_RENDER_DIR", raising=False)
    assert ccs._resolve_chart_render_dir() == pkg_dir


def test_snapshot_republish_registration_id_and_reaped_failed_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Re-published layer rejects stale worker updates; reaped failed entry cannot be overwritten to ready."""
    _enable_channels_env(monkeypatch)
    shared_db = _SharedPostgresStore()
    shared_db.responses[RUN_ID] = {
        "thread_id": THREAD_ID,
        "owner_user_id": USER_ID,
        "turn_index": 1,
        "metadata": {},
    }

    @asynccontextmanager
    async def _open_shared_conn(existing: Any = None):
        yield existing if existing is not None else shared_db.make_conn()

    monkeypatch.setattr(ccs, "get_db_connection", _open_shared_conn)

    ref = _sample_layer_ref("layer-guard-1")
    snap_key = css.build_snapshot_key(THREAD_ID, VALID_SHA256, ref.layer_id)

    async def _run() -> None:
        v1 = await ccs.register_pending_chart_snapshots_in_tx(
            shared_db.make_conn(),
            thread_id=THREAD_ID,
            run_id=RUN_ID,
            user_id=USER_ID,
            bodies=[(ref, _sample_layer_body(ref.layer_id))],
            skip_eligibility_check=True,
        )
        v2 = await ccs.register_pending_chart_snapshots_in_tx(
            shared_db.make_conn(),
            thread_id=THREAD_ID,
            run_id=RUN_ID,
            user_id=USER_ID,
            bodies=[(ref, _sample_layer_body(ref.layer_id))],
            skip_eligibility_check=True,
        )
        assert v1[0]["registration_id"] != v2[0]["registration_id"]

        # Stale worker v1 rejected
        assert (
            await ccs.update_chart_snapshot_status(
                run_id=RUN_ID,
                chart_id=ref.chart_id,
                layer_id=ref.layer_id,
                status="ready",
                snapshot_key=snap_key,
                sha256=VALID_SHA256,
                expected_registration_id=v1[0]["registration_id"],
            )
            is False
        )
        # Reap v2 -> failed
        assert (
            await ccs.expire_stale_pending_chart_snapshots(
                stale_after_seconds=600,
                now=datetime.now(UTC) + timedelta(minutes=15),
            )
            == 1
        )
        # Late v2 worker cannot revive failed -> ready
        assert (
            await ccs.update_chart_snapshot_status(
                run_id=RUN_ID,
                chart_id=ref.chart_id,
                layer_id=ref.layer_id,
                status="ready",
                snapshot_key=snap_key,
                sha256=VALID_SHA256,
                expected_registration_id=v2[0]["registration_id"],
            )
            is False
        )

    asyncio.run(_run())


def test_show_widget_persists_widget_id_and_projector_preserves_it_on_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live push and checkpoint replay both match preview by tool_call_id and carry the same persistent widget_id."""
    from unittest.mock import create_autospec

    import langgraph.config
    from langchain_core.messages import AIMessage, ToolMessage

    from src.tools.widgets.show_widget import create_show_widget_tool

    emitted: list[dict[str, Any]] = []

    def _stream_writer_sig(chunk: Any) -> None:
        emitted.append(chunk)

    writer_spy = create_autospec(_stream_writer_sig, side_effect=emitted.append)
    get_writer_spy = create_autospec(langgraph.config.get_stream_writer, return_value=writer_spy)
    monkeypatch.setattr(langgraph.config, "get_stream_writer", get_writer_spy)

    tool = create_show_widget_tool(backend=None)  # type: ignore[arg-type]
    _content, artifact = asyncio.run(
        tool.coroutine(html="<div>NVDA valuation</div>", title="NVDA Table", tool_call_id="call_widget_99")
    )
    persisted_id = artifact.get("widget_id")
    assert isinstance(persisted_id, str) and persisted_id.startswith("widget_")

    # Live push event uses tool_call_id as artifact_id (for preview matching)
    # and carries persisted widget_id in payload (for deep link & browser storage).
    assert len(emitted) == 1
    live_ev = emitted[0]
    assert live_ev["artifact_type"] == "html_widget"
    assert live_ev["artifact_id"] == "call_widget_99"
    assert live_ev["payload"]["widget_id"] == persisted_id

    msgs = [
        AIMessage(
            id="ai-1",
            content="",
            tool_calls=[{"id": "call_widget_99", "name": "ShowWidget", "args": {"html": "<div>NVDA</div>"}}],
        ),
        ToolMessage(
            id="tool-1",
            tool_call_id="call_widget_99",
            name="ShowWidget",
            content="Widget rendered",
            artifact=artifact,
        ),
    ]
    events = messages_to_history_events(msgs)
    replay_ev = next(
        e for e in events if e.kind == "artifact" and e.data.get("artifact_type") == "html_widget"
    )
    # Checkpoint replay matches live push identically on both call ID and persistent widget_id.
    assert replay_ev.data["artifact_id"] == live_ev["artifact_id"] == "call_widget_99"
    assert replay_ev.data["payload"]["widget_id"] == live_ev["payload"]["widget_id"] == persisted_id


def test_replay_resolves_command_report_linked_snapshots() -> None:
    """resolve_replay_chart_snapshots_by_run maps launching run's command snapshots onto command_report run_id."""
    snap_key = css.build_snapshot_key(THREAD_ID, VALID_SHA256, "layer-cmd-replay")
    launch_snap = {
        "artifact_type": "chart_layer",
        "status": "ready",
        "chart_id": "NVDA:1day",
        "layer_id": "layer-cmd-replay",
        "command_id": "bg-abcdef123456",
        "snapshot_key": snap_key,
        "sha256": VALID_SHA256,
    }
    resolved = asyncio.run(
        ccs.resolve_replay_chart_snapshots_by_run(
            thread_id=THREAD_ID,
            queries=[
                {"turn_index": 1, "metadata": {}},
                {
                    "turn_index": 2,
                    "metadata": {
                        "report_source": {
                            "kind": "command_report",
                            "command_id": "bg-abcdef123456",
                        }
                    },
                },
            ],
            responses_by_turn={
                1: {
                    "conversation_response_id": RUN_ID,
                    "metadata": {"chart_snapshots": [launch_snap]},
                },
                2: {
                    "conversation_response_id": REPORT_RUN_ID,
                    "metadata": {},
                },
            },
        )
    )
    assert REPORT_RUN_ID in resolved
    assert resolved[REPORT_RUN_ID][0]["snapshot_key"] == snap_key


def test_run_end_chart_payload_includes_report_chart_layers_and_outbound_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """get_run_end_chart_payload exposes query report_source/command_reports chart_layers and outbound_blocked on run_end."""
    _enable_channels_env(monkeypatch)
    shared_db = _SharedPostgresStore()
    shared_db.responses[REPORT_RUN_ID] = {
        "thread_id": THREAD_ID,
        "owner_user_id": USER_ID,
        "turn_index": 2,
        "metadata": {},
    }
    shared_db.queries[(THREAD_ID, 2)] = {
        "metadata": {
            "report_source": {
                "kind": "command_report",
                "command_id": "bg-grp-1",
                "chart_layers": [
                    {
                        "workspace_id": WORKSPACE_ID,
                        "chart_id": "NVDA:1day",
                        "symbol": "NVDA",
                        "timeframe": "1day",
                        "layer_id": "layer-grp-1",
                        "title": "NVDA 群聊后台图",
                    }
                ],
            },
            "command_reports": [
                {
                    "command_id": "bg-grp-2",
                    "chart_layers": [
                        {
                            "workspace_id": WORKSPACE_ID,
                            "chart_id": "AAPL:1day",
                            "symbol": "AAPL",
                            "timeframe": "1day",
                            "layer_id": "layer-grp-2",
                            "title": "AAPL 后台图",
                        }
                    ],
                }
            ],
        }
    }

    @asynccontextmanager
    async def _open_shared_conn(existing: Any = None):
        yield existing if existing is not None else shared_db.make_conn()

    monkeypatch.setattr(ccs, "get_db_connection", _open_shared_conn)

    normal = asyncio.run(
        ccs.get_run_end_chart_payload(run_id=REPORT_RUN_ID, thread_id=THREAD_ID)
    )
    assert normal["outbound_blocked"] is False
    assert normal["chart_snapshots"] == []
    assert [c["layer_id"] for c in normal["chart_layers"]] == ["layer-grp-1", "layer-grp-2"]
    assert normal["chart_layers"][0]["title"] == "NVDA 群聊后台图"

    # Restricted turn: outbound_blocked=True, chart_snapshots=[], titles scrubbed from chart_layers
    shared_db.responses[REPORT_RUN_ID]["metadata"][OUTBOUND_BLOCKED_METADATA_KEY] = True
    blocked = asyncio.run(
        ccs.get_run_end_chart_payload(run_id=REPORT_RUN_ID, thread_id=THREAD_ID)
    )
    assert blocked["outbound_blocked"] is True
    assert blocked["chart_snapshots"] == []
    assert len(blocked["chart_layers"]) == 2
    assert all("title" not in c for c in blocked["chart_layers"])


def test_automation_settlement_forwards_own_run_id_to_finish_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_finish_held_run and _finish_here forward the settlement job's own run_id into automation_delivery.finish_run."""
    from src.server.services import automation_delivery, automation_settlement

    captured: list[dict[str, Any]] = []

    async def _fake_gateway_request(method: str, path: str, **kwargs: Any) -> Any:
        captured.append({"method": method, "path": path, **kwargs})
        return type("Resp", (), {"status": 200, "data": {"targets": []}})()

    monkeypatch.setattr(
        automation_delivery.messaging,
        "gateway_request",
        _fake_gateway_request,
    )
    exec_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    own_run_id = "run-auto-settlement-1"
    automation = {
        "automation_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        "user_id": USER_ID,
        "delivery_targets": ["feishu:@me"],
    }
    target = automation_delivery.Target(
        entry="feishu:@me", address="feishu:@me", name="Feishu DM", ok=True
    )
    delivery = automation_delivery.Delivery(id=exec_id, targets=[target])
    assert delivery.held is True

    asyncio.run(
        automation_delivery.finish_run(
            automation,
            exec_id,
            "completed",
            targets=[target],
            final_text="Done",
            thread_id=THREAD_ID,
            run_id=own_run_id,
        )
    )
    assert len(captured) == 1
    assert captured[0]["body"]["run_id"] == own_run_id
    assert captured[0]["body"]["thread_id"] == THREAD_ID

    # Also verify _finish_held_run passes job/payload run_id into finish_run
    finish_calls: list[dict[str, Any]] = []

    async def _fake_finish_run(*args: Any, **kwargs: Any) -> Any:
        finish_calls.append({"args": args, "kwargs": kwargs})
        return automation_delivery.Finish([], retry=False, answered=True)

    monkeypatch.setattr(automation_delivery, "finish_run", _fake_finish_run)
    monkeypatch.setattr(
        automation_settlement.auto_db,
        "get_automation",
        create_autospec(automation_settlement.auto_db.get_automation, return_value=automation),
    )
    monkeypatch.setattr(
        automation_settlement,
        "_keep_record",
        create_autospec(automation_settlement._keep_record, return_value=True),
    )
    asyncio.run(
        automation_settlement._finish_held_run(
            {
                "hook_outbox_id": "job-1",
                "conversation_thread_id": THREAD_ID,
                "run_id": own_run_id,
                "attempts": 1,
                "payload": {
                    "execution_id": exec_id,
                    "automation_id": automation["automation_id"],
                    "user_id": USER_ID,
                    "run_id": own_run_id,
                    "status": "completed",
                    "final_text": "Done",
                    "delivery": automation_delivery.stamp(delivery),
                },
            }
        )
    )
    assert len(finish_calls) == 1
    assert finish_calls[0]["kwargs"]["run_id"] == own_run_id


def test_at_me_download_requires_exact_delivery_key_attempt_and_weixin_account_gen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """@me download validates the exact (delivery_key, delivery_attempt) row and requires matching Weixin account_id + bot_generation."""
    _enable_channels_env(monkeypatch)
    shared_db = _SharedPostgresStore()
    snap_key = css.build_snapshot_key(THREAD_ID, VALID_SHA256, "layer-me-1")
    shared_db.responses[RUN_ID] = {
        "thread_id": THREAD_ID,
        "owner_user_id": USER_ID,
        "turn_index": 1,
        "metadata": {
            "chart_snapshots": [
                {
                    "artifact_type": "chart_layer",
                    "status": "ready",
                    "workspace_id": WORKSPACE_ID,
                    "chart_id": "NVDA:1day",
                    "layer_id": "layer-me-1",
                    "title": "Pinned Test",
                    "snapshot_key": snap_key,
                    "sha256": VALID_SHA256,
                    "size_bytes": len(VALID_PNG),
                    "width": 1200,
                    "height": 720,
                }
            ]
        },
    }
    shared_db.identities[(USER_ID, "feishu")] = {
        "user_id": USER_ID,
        "platform": "feishu",
        "platform_user_id": "ou_alice",
    }
    wx_acct_id = "55555555-5555-4555-8555-555555555555"
    shared_db.weixin_accounts[USER_ID] = {
        "account_id": wx_acct_id,
        "user_id": USER_ID,
        "ilink_user_id": "wx_alice",
        "bot_generation": 3,
        "status": "active",
    }
    # Two Feishu in_flight deliveries on same run: one pinned, one unpinned
    shared_db.deliveries.extend(
        [
            {
                "delivery_key": f"fallback:{RUN_ID}",
                "kind": "fallback",
                "user_id": USER_ID,
                "thread_id": THREAD_ID,
                "run_id": RUN_ID,
                "platform": "feishu",
                "target_address": "feishu:@me",
                "status": "in_flight",
                "delivery_attempt": 1,
                "is_current": True,
                "dm_recipient_platform_user_id": "ou_alice",
            },
            {
                "delivery_key": f"charts:{RUN_ID}",
                "kind": "fallback",
                "user_id": USER_ID,
                "thread_id": THREAD_ID,
                "run_id": RUN_ID,
                "platform": "feishu",
                "target_address": "feishu:@me",
                "status": "in_flight",
                "delivery_attempt": 2,
                "is_current": True,
                "dm_recipient_platform_user_id": None,
            },
            # Weixin delivery missing account_id / bot_generation
            {
                "delivery_key": f"charts-wx-missing:{RUN_ID}",
                "kind": "fallback",
                "user_id": USER_ID,
                "thread_id": THREAD_ID,
                "run_id": RUN_ID,
                "platform": "weixin",
                "target_address": "weixin:@me",
                "status": "in_flight",
                "delivery_attempt": 1,
                "is_current": True,
                "dm_recipient_platform_user_id": "wx_alice",
                "weixin_recipient_id": "wx_alice",
                "weixin_account_id": None,
                "weixin_bot_generation": None,
            },
            # Weixin delivery with exact account_id + bot_generation
            {
                "delivery_key": f"charts-wx-ok:{RUN_ID}",
                "kind": "fallback",
                "user_id": USER_ID,
                "thread_id": THREAD_ID,
                "run_id": RUN_ID,
                "platform": "weixin",
                "target_address": "weixin:@me",
                "status": "in_flight",
                "delivery_attempt": 1,
                "is_current": True,
                "dm_recipient_platform_user_id": "wx_alice",
                "weixin_recipient_id": "wx_alice",
                "weixin_account_id": wx_acct_id,
                "weixin_bot_generation": 3,
            },
        ]
    )

    @asynccontextmanager
    async def _open_shared_conn(existing: Any = None):
        yield existing if existing is not None else shared_db.make_conn()

    async def _fake_verify_epoch(
        _cur: Any,
        gateway_epoch: int | None,
        *,
        required: bool = False,
        platform: str | None = None,
        **_kw: Any,
    ) -> int | None:
        if (required or platform == "weixin") and gateway_epoch is None:
            raise wx_db.StaleGatewayEpochError("Missing X-Gateway-Epoch")
        return gateway_epoch

    monkeypatch.setattr(ccs, "get_db_connection", _open_shared_conn)
    monkeypatch.setattr(wx_db, "verify_gateway_epoch_in_tx", _fake_verify_epoch)
    monkeypatch.setattr(
        cg_db,
        "check_team_member_status_live",
        create_autospec(cg_db.check_team_member_status_live, return_value="active"),
    )
    monkeypatch.setattr(
        cg_db,
        "get_user_tier",
        create_autospec(cg_db.get_user_tier, return_value="internal"),
    )

    # 1. Missing delivery_key / delivery_attempt -> denied even though a pinned delivery exists on same run
    with pytest.raises(HTTPException) as exc_missing:
        asyncio.run(
            ccs.download_verified_chart_snapshot(
                snapshot_key=snap_key,
                run_id=RUN_ID,
                target_address="feishu:@me",
                get_bytes_fn=lambda _k: VALID_PNG,
            )
        )
    assert exc_missing.value.status_code == 403
    assert exc_missing.value.detail["code"] == "snapshot_recipient_denied"

    # 2. Target delivery lacks pinned recipient -> denied (other pinned in_flight delivery cannot authorize it)
    with pytest.raises(HTTPException) as exc_unpinned:
        asyncio.run(
            ccs.download_verified_chart_snapshot(
                snapshot_key=snap_key,
                run_id=RUN_ID,
                target_address="feishu:@me",
                delivery_key=f"charts:{RUN_ID}",
                delivery_attempt=2,
                get_bytes_fn=lambda _k: VALID_PNG,
            )
        )
    assert exc_unpinned.value.status_code == 403
    assert exc_unpinned.value.detail["code"] == "snapshot_recipient_denied"

    # 3. Stale delivery_attempt -> denied
    with pytest.raises(HTTPException) as exc_attempt:
        asyncio.run(
            ccs.download_verified_chart_snapshot(
                snapshot_key=snap_key,
                run_id=RUN_ID,
                target_address="feishu:@me",
                delivery_key=f"fallback:{RUN_ID}",
                delivery_attempt=99,
                get_bytes_fn=lambda _k: VALID_PNG,
            )
        )
    assert exc_attempt.value.status_code == 403

    # 4. Weixin delivery missing account_id / bot_generation -> denied
    with pytest.raises(HTTPException) as exc_wx_missing:
        asyncio.run(
            ccs.download_verified_chart_snapshot(
                snapshot_key=snap_key,
                run_id=RUN_ID,
                target_address="weixin:@me",
                delivery_key=f"charts-wx-missing:{RUN_ID}",
                delivery_attempt=1,
                gateway_epoch=7,
                get_bytes_fn=lambda _k: VALID_PNG,
            )
        )
    assert exc_wx_missing.value.status_code == 403
    assert exc_wx_missing.value.detail["code"] == "snapshot_recipient_denied"

    # 5. Exact Weixin delivery with matching account_id + bot_generation -> succeeds
    data, mime, _fname = asyncio.run(
        ccs.download_verified_chart_snapshot(
            snapshot_key=snap_key,
            run_id=RUN_ID,
            target_address="weixin:@me",
            delivery_key=f"charts-wx-ok:{RUN_ID}",
            delivery_attempt=1,
            gateway_epoch=7,
            get_bytes_fn=lambda _k: VALID_PNG,
        )
    )
    assert data == VALID_PNG
    assert mime == "image/png"


def test_headless_chart_render_timeout_and_cancel_close_only_context_before_releasing_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Timeout and task cancellation close only the current BrowserContext (not shared browser) before releasing slot lock."""
    from playwright.async_api import Browser, BrowserContext, Page

    from src.server.services import headless_browser as hb

    render_dir = tmp_path / "render"
    render_dir.mkdir()
    (render_dir / ck_renderer.ENTRY).write_text("<html></html>", encoding="utf-8")
    monkeypatch.setenv("CHARTKIT_RENDER_DIR", str(render_dir))
    _enable_channels_env(monkeypatch)

    orig_use_browser = hb.use_browser
    close_browser_spy = create_autospec(hb.close_browser)
    monkeypatch.setattr(hb, "close_browser", close_browser_spy)

    # Part A: Render timeout inside render_and_store_chart_snapshot closes ONLY context,
    # leaves shared browser open, and releases slot lock only after context.close() completes.
    shared_db = _SharedPostgresStore()
    shared_db.responses[RUN_ID] = {
        "thread_id": THREAD_ID,
        "owner_user_id": USER_ID,
        "turn_index": 1,
        "metadata": {},
    }

    @asynccontextmanager
    async def _open_shared_conn(existing: Any = None):
        yield existing if existing is not None else shared_db.make_conn()

    monkeypatch.setattr(ccs, "get_db_connection", _open_shared_conn)

    async def _prefetch_ok(**_kw: Any) -> dict[str, Any]:
        return {"symbol": "NVDA", "data": [], "timezone": "America/New_York"}

    async def _run_timeout_scenario() -> dict[str, Any]:
        browser = create_autospec(Browser, instance=True)
        context = create_autospec(BrowserContext, instance=True)
        page = create_autospec(Page, instance=True)
        context_closed = asyncio.Event()
        lock_released_after_context_close: list[bool] = []

        async def _slow_context_close() -> None:
            await asyncio.sleep(0.05)
            context_closed.set()

        async def _hang_wait_for_function(*_a: Any, **_kw: Any) -> Any:
            await asyncio.sleep(5.0)

        context.close.side_effect = _slow_context_close
        context.new_page.return_value = page
        page.wait_for_function.side_effect = _hang_wait_for_function
        browser.new_context.return_value = context

        @asynccontextmanager
        async def _use_browser_impl(launch_timeout_s: float | None = None):
            _ = launch_timeout_s
            yield browser

        monkeypatch.setattr(
            hb,
            "use_browser",
            create_autospec(orig_use_browser, side_effect=_use_browser_impl),
        )

        @asynccontextmanager
        async def _slot_cm_impl(
            *,
            timeout_s: float = css.CHANNEL_SNAPSHOT_LOCK_WAIT_TIMEOUT_S,
            max_concurrency: int | None = None,
            local_concurrency: int | None = 1,
            poll_interval_s: float = 0.2,
            conn_factory: Any = None,
        ):
            _ = (timeout_s, max_concurrency, local_concurrency, poll_interval_s, conn_factory)
            try:
                yield 0
            finally:
                lock_released_after_context_close.append(context_closed.is_set())

        slot_cm_spec = create_autospec(
            css.acquire_snapshot_render_slot, side_effect=_slot_cm_impl
        )

        t_start = time.monotonic()
        res = await ccs.render_and_store_chart_snapshot(
            thread_id=THREAD_ID,
            run_id=RUN_ID,
            user_id=USER_ID,
            ref=_sample_layer_ref("layer-timeout-1"),
            layer_body=_sample_layer_body("layer-timeout-1"),
            render_timeout_s=0.08,
            prefetch_fn=_prefetch_ok,
            put_bytes_fn=lambda *_a, **_kw: True,
            slot_ctx_fn=slot_cm_spec,
        )
        assert time.monotonic() - t_start < 3.0
        assert res["status"] == "failed"
        assert "SnapshotUnavailable" in str(res.get("error") or "")
        assert context_closed.is_set()
        context.close.assert_awaited_once()
        browser.close.assert_not_awaited()
        close_browser_spy.assert_not_awaited()
        assert lock_released_after_context_close == [True]
        return res

    asyncio.run(_run_timeout_scenario())

    # Part B: Cancelling render_and_store_chart_snapshot closes ONLY context,
    # leaves shared browser open, and holds slot lock until context.close() completes.
    async def _run_cancel_scenario() -> None:
        browser = create_autospec(Browser, instance=True)
        context = create_autospec(BrowserContext, instance=True)
        page = create_autospec(Page, instance=True)
        render_started = asyncio.Event()
        context_closed = asyncio.Event()
        lock_released_after_context_close: list[bool] = []

        async def _slow_context_close() -> None:
            await asyncio.sleep(0.06)
            context_closed.set()

        async def _hang_goto(*_a: Any, **_kw: Any) -> Any:
            render_started.set()
            await asyncio.sleep(5.0)

        context.close.side_effect = _slow_context_close
        context.new_page.return_value = page
        page.goto.side_effect = _hang_goto
        browser.new_context.return_value = context

        @asynccontextmanager
        async def _use_browser_impl(launch_timeout_s: float | None = None):
            _ = launch_timeout_s
            yield browser

        monkeypatch.setattr(
            hb,
            "use_browser",
            create_autospec(orig_use_browser, side_effect=_use_browser_impl),
        )

        @asynccontextmanager
        async def _slot_cm_impl(
            *,
            timeout_s: float = css.CHANNEL_SNAPSHOT_LOCK_WAIT_TIMEOUT_S,
            max_concurrency: int | None = None,
            local_concurrency: int | None = 1,
            poll_interval_s: float = 0.2,
            conn_factory: Any = None,
        ):
            _ = (timeout_s, max_concurrency, local_concurrency, poll_interval_s, conn_factory)
            try:
                yield 0
            finally:
                lock_released_after_context_close.append(context_closed.is_set())

        slot_cm_spec = create_autospec(
            css.acquire_snapshot_render_slot, side_effect=_slot_cm_impl
        )

        task = asyncio.create_task(
            ccs.render_and_store_chart_snapshot(
                thread_id=THREAD_ID,
                run_id=RUN_ID,
                user_id=USER_ID,
                ref=_sample_layer_ref("layer-cancel-1"),
                layer_body=_sample_layer_body("layer-cancel-1"),
                prefetch_fn=_prefetch_ok,
                put_bytes_fn=lambda *_a, **_kw: True,
                slot_ctx_fn=slot_cm_spec,
            )
        )
        await asyncio.wait_for(render_started.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert context_closed.is_set()
        context.close.assert_awaited_once()
        browser.close.assert_not_awaited()
        close_browser_spy.assert_not_awaited()
        assert lock_released_after_context_close == [True]

    asyncio.run(_run_cancel_scenario())


def test_resolve_verified_automation_run_id_requires_explicit_link() -> None:
    """_resolve_verified_automation_run_id rejects candidate run_id when neither automation_executions nor response metadata links to execution_id."""
    exec_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    other_exec_id = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

    class _FakeVerifyCur:
        def __init__(
            self,
            resp_row: dict[str, Any] | None,
            exec_row: dict[str, Any] | None,
        ) -> None:
            self._resp_row = resp_row
            self._exec_row = exec_row
            self._next: dict[str, Any] | None = None

        async def execute(self, sql: str, _params: Any = ()) -> None:
            norm = " ".join(sql.split()).upper()
            if "FROM CONVERSATION_RESPONSES" in norm:
                self._next = self._resp_row
            elif "FROM AUTOMATION_EXECUTIONS" in norm:
                self._next = self._exec_row
            else:
                self._next = None

        async def fetchone(self) -> dict[str, Any] | None:
            return self._next

    async def _check(
        resp_row: dict[str, Any] | None,
        exec_row: dict[str, Any] | None,
    ) -> str | None:
        return await cg_db._resolve_verified_automation_run_id(
            _FakeVerifyCur(resp_row, exec_row),
            execution_id=exec_id,
            owner_user_id=USER_ID,
            thread_id=THREAD_ID,
            candidate_run_id=RUN_ID,
        )

    base_resp = {
        "conversation_response_id": RUN_ID,
        "thread_id": THREAD_ID,
        "metadata": {},
        "owner_user_id": USER_ID,
    }

    # 1. Missing automation_executions row AND no metadata.automation_execution_id -> MUST reject
    assert asyncio.run(_check(base_resp, None)) is None

    # 2. automation_executions exists without run_id AND no metadata.automation_execution_id -> MUST reject
    assert (
        asyncio.run(
            _check(
                base_resp,
                {
                    "execution_id": exec_id,
                    "thread_id": THREAD_ID,
                    "run_id": None,
                    "owner_user_id": USER_ID,
                },
            )
        )
        is None
    )

    # 3. automation_executions points to a different run_id -> MUST reject even if metadata matches
    assert (
        asyncio.run(
            _check(
                {**base_resp, "metadata": {"automation_execution_id": exec_id}},
                {
                    "execution_id": exec_id,
                    "thread_id": THREAD_ID,
                    "run_id": REPORT_RUN_ID,
                    "owner_user_id": USER_ID,
                },
            )
        )
        is None
    )

    # 4. Response metadata belongs to a different execution -> MUST reject
    assert (
        asyncio.run(
            _check(
                {**base_resp, "metadata": {"automation_execution_id": other_exec_id}},
                {
                    "execution_id": exec_id,
                    "thread_id": THREAD_ID,
                    "run_id": RUN_ID,
                    "owner_user_id": USER_ID,
                },
            )
        )
        is None
    )

    # 5. automation_executions explicitly points to candidate run_id -> accepted
    assert (
        asyncio.run(
            _check(
                base_resp,
                {
                    "execution_id": exec_id,
                    "thread_id": THREAD_ID,
                    "run_id": RUN_ID,
                    "owner_user_id": USER_ID,
                },
            )
        )
        == RUN_ID
    )

    # 6. No automation_executions row, but response metadata explicitly records execution_id -> accepted
    assert (
        asyncio.run(
            _check(
                {**base_resp, "metadata": {"automation_execution_id": exec_id}},
                None,
            )
        )
        == RUN_ID
    )


def test_run_end_chart_payload_returns_unknown_outbound_blocked_on_missing_or_mismatched_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """get_run_end_chart_payload returns outbound_blocked=None when run is missing or thread mismatches, and finalization preserves unknown."""
    from src.server.services.runs import finalization as runs_finalization

    _enable_channels_env(monkeypatch)
    shared_db = _SharedPostgresStore()
    shared_db.responses[RUN_ID] = {
        "thread_id": THREAD_ID,
        "owner_user_id": USER_ID,
        "turn_index": 1,
        "metadata": {},
    }

    @asynccontextmanager
    async def _open_shared_conn(existing: Any = None):
        yield existing if existing is not None else shared_db.make_conn()

    monkeypatch.setattr(ccs, "get_db_connection", _open_shared_conn)

    # 1. Empty run_id -> outbound_blocked is None (unknown)
    empty_res = asyncio.run(ccs.get_run_end_chart_payload(run_id="", thread_id=THREAD_ID))
    assert empty_res["outbound_blocked"] is None

    # 2. Missing run row -> outbound_blocked is None (unknown)
    missing_res = asyncio.run(
        ccs.get_run_end_chart_payload(run_id="run-does-not-exist", thread_id=THREAD_ID)
    )
    assert missing_res["outbound_blocked"] is None
    assert missing_res["chart_snapshots"] == []

    # 3. Thread mismatch -> outbound_blocked is None (unknown)
    other_tid = "99999999-9999-4999-8999-999999999999"
    mismatch_res = asyncio.run(
        ccs.get_run_end_chart_payload(run_id=RUN_ID, thread_id=other_tid)
    )
    assert mismatch_res["outbound_blocked"] is None
    assert mismatch_res["chart_snapshots"] == []

    # 4. finalization.assemble_finalize_artifacts MUST NOT coerce None into False
    from src.server.database.runs import steers as runs_steers_db

    monkeypatch.setattr(
        runs_steers_db,
        "list_delivered_steers",
        create_autospec(runs_steers_db.list_delivered_steers, return_value=[]),
    )
    fin_meta: dict[str, Any] = {"user_id": USER_ID, "workspace_id": WORKSPACE_ID}
    asyncio.run(
        runs_finalization.assemble_finalize_artifacts(
            (other_tid, RUN_ID),
            metadata=fin_meta,
            status="completed",
            phase="completion",
            interrupt_reason=None,
            pause_message=None,
            error=None,
            handler=None,
            cancelled_by_user=False,
            workspace_id=WORKSPACE_ID,
            recorded_as=USER_ID,
        )
    )
    assert "persisted_outbound_blocked" not in fin_meta
    assert "persisted_chart_snapshots" not in fin_meta


def test_bw2_internal_thread_run_replay_endpoint_ownership_and_direct_run_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BW2: read-only run-scoped replay endpoint in channels_router reads a target run directly
    by run_id regardless of how many newer turns exist, enforces the same ownership checks as
    /messages/replay, and is registered in DALTON_ROUTE_CAPABILITY_REGISTRY.
    """
    from types import SimpleNamespace

    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient

    from src.dalton.app import channels_router as cr_mod
    from src.dalton.capabilities import (
        DALTON_ROUTE_CAPABILITY_REGISTRY,
        CapabilityId,
    )
    from src.server.database.conversation import replay_rows as replay_rows_mod
    from src.server.services import account as account_mod
    from src.server.services import membership as membership_mod
    from src.server.services.account_contract import Account, Org
    from src.server.services.history.replay import pages as replay_mod
    from src.server.services.history.replay.lines import Line
    from src.server.utils import api as api_mod

    _enable_channels_env(monkeypatch)
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "test-bw2-service-token-32bytes!!")
    monkeypatch.setattr(api_mod, "_SERVICE_TOKEN", "test-bw2-service-token-32bytes!!")
    monkeypatch.setattr(membership_mod, "teams_door_open", lambda: False)

    platforms_mock = create_autospec(
        cr_mod.resolve_authorized_automation_run_platforms,
        return_value=["feishu"],
    )
    monkeypatch.setattr(
        cr_mod,
        "resolve_authorized_automation_run_platforms",
        platforms_mock,
    )

    # 1) Route must be registered under CHANNEL_GATEWAY capability
    assert (
        DALTON_ROUTE_CAPABILITY_REGISTRY.get(
            ("channels_router.py", "internal_thread_run_replay_endpoint")
        )
        == CapabilityId.CHANNEL_GATEWAY
    )

    # Build a synthetic thread with 600 turns; target run is turn 1 (beyond 500-turn pagination)
    deep_run_id = "run-turn-1-of-600"
    responses_by_turn: dict[int, dict[str, Any]] = {
        1: {
            "conversation_response_id": deep_run_id,
            "turn_index": 1,
            "metadata": {
                "chart_snapshots": [
                    {
                        "chart_id": "NVDA:1day",
                        "layer_id": "layer-bw2-1",
                        "status": "ready",
                        "snapshot_key": f"channel-snapshots/{THREAD_ID}/abc/chart_layer-bw2-1.png",
                    }
                ],
                "colleague_outbound_blocked": False,
            },
        },
        600: {
            "conversation_response_id": "run-turn-600-latest",
            "turn_index": 600,
            "metadata": {},
        },
    }
    fake_rows = SimpleNamespace(
        thread_id=THREAD_ID,
        owner_id=USER_ID,
        workspace_owner_id=USER_ID,
        thread={"workspace_id": WORKSPACE_ID, "latest_run_id": "run-turn-600-latest"},
        queries=[{"turn_index": 1, "metadata": {}}, {"turn_index": 600, "metadata": {}}],
        responses_by_turn=responses_by_turn,
        open_runs={},
    )

    get_replay_mock = create_autospec(
        replay_rows_mod.get_replay_thread_data,
        return_value=fake_rows,
    )
    monkeypatch.setattr(replay_rows_mod, "get_replay_thread_data", get_replay_mock)

    captured_read_kwargs: list[dict[str, Any]] = []

    async def _fake_read_replay_page(rows: Any, **kwargs: Any):
        captured_read_kwargs.append(dict(kwargs))
        return (
            SimpleNamespace(
                lines=[
                    Line(
                        event="user_message",
                        data_json=json.dumps({"turn_index": 1, "run_id": deep_run_id}),
                        flags=0,
                    ),
                    Line(
                        event="artifact",
                        data_json=json.dumps(
                            {
                                "artifact_type": "chart_layer",
                                "artifact_id": "layer-bw2-1",
                                "response_id": deep_run_id,
                                "payload": {
                                    "chart_id": "NVDA:1day",
                                    "layer_id": "layer-bw2-1",
                                    "title": "Deep Turn 1 Chart",
                                },
                            }
                        ),
                        flags=0,
                    ),
                ],
                first_turn_index=1,
                has_more=False,
            ),
            "checkpoint",
        )

    read_replay_mock = create_autospec(
        replay_mod.read_replay_page, side_effect=_fake_read_replay_page
    )
    monkeypatch.setattr(replay_mod, "read_replay_page", read_replay_mock)
    monkeypatch.setattr(
        replay_mod,
        "finish_lines",
        create_autospec(replay_mod.finish_lines, return_value=None),
    )
    monkeypatch.setattr(
        ccs,
        "resolve_replay_chart_snapshots_by_run",
        create_autospec(
            ccs.resolve_replay_chart_snapshots_by_run,
            return_value={
                deep_run_id: [
                    {
                        "chart_id": "NVDA:1day",
                        "layer_id": "layer-bw2-1",
                        "status": "ready",
                    }
                ]
            },
        ),
    )

    from src.dalton import settings as dalton_settings

    multiuser_mock = create_autospec(
        dalton_settings.is_dalton_multiuser_auth_enabled, return_value=False
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_multiuser_auth_enabled",
        multiuser_mock,
    )

    app = FastAPI()
    app.include_router(cr_mod.channels_router, prefix="/api/v1/dalton")
    client = TestClient(app)
    svc_headers = {
        "X-Service-Token": "test-bw2-service-token-32bytes!!",
        "X-User-Id": USER_ID,
    }

    # 2) Owner reads turn 1 directly by run_id -> 200 SSE, read-only (persist=False), scoped to turn 1
    r_ok = client.get(
        f"/api/v1/dalton/channels/internal/threads/{THREAD_ID}/runs/{deep_run_id}/replay",
        headers=svc_headers,
    )
    assert r_ok.status_code == 200
    assert "text/event-stream" in r_ok.headers["content-type"]
    assert captured_read_kwargs[-1]["before_turn"] == 2
    assert captured_read_kwargs[-1]["limit"] == 1
    assert captured_read_kwargs[-1]["persist"] is False
    assert "layer-bw2-1" in r_ok.text
    assert "chart_snapshots_by_run" in r_ok.text
    assert "outbound_blocked_by_run" in r_ok.text

    # 3) Non-owner is rejected with 403 Forbidden (matches /messages/replay ownership check)
    r_forbid = client.get(
        f"/api/v1/dalton/channels/internal/threads/{THREAD_ID}/runs/{deep_run_id}/replay",
        headers={
            "X-Service-Token": "test-bw2-service-token-32bytes!!",
            "X-User-Id": "user-bob-other",
        },
    )
    assert r_forbid.status_code == 403

    # 4) Unknown run_id returns 404
    r_missing = client.get(
        f"/api/v1/dalton/channels/internal/threads/{THREAD_ID}/runs/run-does-not-exist/replay",
        headers=svc_headers,
    )
    assert r_missing.status_code == 404

    # 5) Multiuser auth enabled -> delegates to require_thread_access; denied returns 403
    from src.dalton import sharing as dalton_sharing

    multiuser_mock.return_value = True
    monkeypatch.setattr(
        dalton_sharing,
        "require_thread_access",
        create_autospec(
            dalton_sharing.require_thread_access,
            side_effect=HTTPException(status_code=403, detail="Forbidden"),
        ),
    )
    r_shared_deny = client.get(
        f"/api/v1/dalton/channels/internal/threads/{THREAD_ID}/runs/{deep_run_id}/replay",
        headers={
            "X-Service-Token": "test-bw2-service-token-32bytes!!",
            "X-User-Id": "user-bob-other",
        },
    )
    assert r_shared_deny.status_code == 403

    # 6) Suspended account MUST be refused with 403 via ServiceUserId -> admit_caller
    suspended_account = Account(
        org=Org("org-1", "Acme", suspended=True),
        features={"teams": True},
    )
    monkeypatch.setattr(membership_mod, "teams_door_open", lambda: True)
    monkeypatch.setattr(
        account_mod,
        "read_standing",
        create_autospec(
            account_mod.read_standing,
            return_value=account_mod.Standing(suspended_account, suspended_account),
        ),
    )
    r_suspended = client.get(
        f"/api/v1/dalton/channels/internal/threads/{THREAD_ID}/runs/{deep_run_id}/replay",
        headers=svc_headers,
    )
    assert r_suspended.status_code == 403
    monkeypatch.setattr(membership_mod, "teams_door_open", lambda: False)

    # 7) Platform sub-capability disabled (CHANNEL_FEISHU off while CHANNEL_GATEWAY stays on) -> 403
    multiuser_mock.return_value = False
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "false")
    r_plat_off = client.get(
        f"/api/v1/dalton/channels/internal/threads/{THREAD_ID}/runs/{deep_run_id}/replay",
        headers=svc_headers,
    )
    assert r_plat_off.status_code == 403
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "true")

    # 8) No authorized automation target for this run -> 403
    platforms_mock.return_value = []
    r_no_target = client.get(
        f"/api/v1/dalton/channels/internal/threads/{THREAD_ID}/runs/{deep_run_id}/replay",
        headers=svc_headers,
    )
    assert r_no_target.status_code == 403
    platforms_mock.return_value = ["feishu"]

    # 9) When read_replay_page returns a page whose events do NOT carry target run_id,
    #    replay_done MUST NOT stamp `run_id: deep_run_id`.
    async def _fake_wrong_page(rows: Any, **kwargs: Any):
        return (
            SimpleNamespace(
                lines=[
                    Line(
                        event="user_message",
                        data_json=json.dumps({"turn_index": 2, "run_id": "run-wrong-turn"}),
                        flags=0,
                    ),
                ],
                first_turn_index=2,
                has_more=False,
            ),
            "checkpoint",
        )

    read_replay_mock.side_effect = _fake_wrong_page
    r_wrong = client.get(
        f"/api/v1/dalton/channels/internal/threads/{THREAD_ID}/runs/{deep_run_id}/replay",
        headers=svc_headers,
    )
    assert r_wrong.status_code == 200
    assert f'"run_id": "{deep_run_id}"' not in r_wrong.text
    assert "run-wrong-turn" not in r_wrong.text

    # 10) When read_replay_page(limit=1) returns BOTH an earlier committed turn (turn 0)
    #     and the subsequent uncheckpointed target turn (turn 1), the route MUST emit ONLY
    #     target turn 1's events and strip turn 0's events completely.
    async def _fake_mixed_two_turn_page(rows: Any, **kwargs: Any):
        return (
            SimpleNamespace(
                lines=[
                    Line(
                        event="user_message",
                        data_json=json.dumps({"turn_index": 0, "run_id": "run-prev-committed"}),
                        flags=0,
                    ),
                    Line(
                        event="artifact",
                        data_json=json.dumps(
                            {
                                "turn_index": 0,
                                "response_id": "run-prev-committed",
                                "artifact_type": "chart_layer",
                                "artifact_id": "layer-prev-leak",
                                "payload": {"chart_id": "AAPL:1day", "layer_id": "layer-prev-leak"},
                            }
                        ),
                        flags=0,
                    ),
                    Line(
                        event="user_message",
                        data_json=json.dumps({"turn_index": 1, "run_id": deep_run_id}),
                        flags=0,
                    ),
                    Line(
                        event="artifact",
                        data_json=json.dumps(
                            {
                                "turn_index": 1,
                                "response_id": deep_run_id,
                                "artifact_type": "html_widget",
                                "artifact_id": "widget-target-only",
                                "payload": {"title": "Target Widget"},
                            }
                        ),
                        flags=0,
                    ),
                ],
                first_turn_index=0,
                has_more=False,
            ),
            "checkpoint",
        )

    read_replay_mock.side_effect = _fake_mixed_two_turn_page
    r_filtered = client.get(
        f"/api/v1/dalton/channels/internal/threads/{THREAD_ID}/runs/{deep_run_id}/replay",
        headers=svc_headers,
    )
    assert r_filtered.status_code == 200
    assert "run-prev-committed" not in r_filtered.text
    assert "layer-prev-leak" not in r_filtered.text
    assert "widget-target-only" in r_filtered.text
    assert f'"run_id": "{deep_run_id}"' in r_filtered.text


@pytest.mark.asyncio
async def test_bw2_resolve_authorized_automation_run_platforms() -> None:
    """BW2: `resolve_authorized_automation_run_platforms` extracts only `ok=True` target platforms
    and strictly matches `(thread_id, run_id)` without NULL wildcards."""
    from contextlib import asynccontextmanager

    import psycopg

    from src.dalton.database import channel_gateway as cg_db

    fake_cur = create_autospec(psycopg.AsyncCursor, instance=True)
    fake_cur.fetchall.return_value = [
        {
            "targets": [
                {"entry": "feishu:@me", "address": "feishu:@me", "ok": True},
                {"entry": "discord:123", "address": "discord:123", "ok": False},
                {"entry": "wechat:@me", "address": "wechat:@me", "ok": True},
                {"entry": "feishu:oc_grp", "address": "feishu:oc_grp", "ok": True},
            ]
        }
    ]
    fake_conn = create_autospec(psycopg.AsyncConnection, instance=True)

    @asynccontextmanager
    async def _cur_ctx(*args: Any, **kwargs: Any):
        yield fake_cur

    fake_conn.cursor.side_effect = _cur_ctx

    platforms = await cg_db.resolve_authorized_automation_run_platforms(
        thread_id=THREAD_ID,
        run_id="run-auto-1",
        user_id=USER_ID,
        execution_id="22222222-2222-4222-8222-222222222222",
        conn=fake_conn,
    )
    assert platforms == ["feishu", "weixin"]
    sql_with_exec = str(fake_cur.execute.call_args_list[0].args[0])
    assert "IS NULL" not in sql_with_exec.upper()
    assert "thread_id = %s::uuid" in sql_with_exec
    assert "run_id = %s" in sql_with_exec

    # Also verify non-execution_id query requires exact `(thread_id, run_id)` with NO NULL wildcard
    await cg_db.resolve_authorized_automation_run_platforms(
        thread_id=THREAD_ID,
        run_id="run-auto-1",
        user_id=USER_ID,
        execution_id=None,
        conn=fake_conn,
    )
    sql_without_exec = str(fake_cur.execute.call_args_list[1].args[0])
    assert "IS NULL" not in sql_without_exec.upper()
    assert "thread_id = %s::uuid" in sql_without_exec
    assert "run_id = %s" in sql_without_exec
