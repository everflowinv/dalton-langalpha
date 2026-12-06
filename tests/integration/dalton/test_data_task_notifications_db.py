"""Real PostgreSQL + local HTTP integration tests for Dalton data-task report notifications.

Reads the isolated test database DSN from ``DALTON_CHANNEL_GATEWAY_TEST_DSN``
(or ``DALTON_TEST_DB_DSN`` / ``TEST_DATABASE_URL``), requiring a ``_test`` database name.
Exercises real ``dalton_data_task_defs``, ``dalton_data_task_runs``, ``dalton_notify_deliveries``,
``dalton_channel_identities``, ``dalton_channel_user_settings``, ``dalton_channel_chat_bindings``,
and ``dalton_channel_deliveries`` tables plus the internal FastAPI router.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import struct
from typing import Any
from unittest.mock import create_autospec
from urllib.parse import urlsplit
from uuid import uuid4
import zlib

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import FastAPI
import httpx
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
import pytest
import pytest_asyncio

from src.dalton import access_tiers as access_tiers_mod
from src.dalton.app import data_task_notifications_router as dtn_router_mod
from src.dalton.app.router import router as dalton_router
from src.dalton.auth import roles as roles_mod
from src.dalton.data_jobs.container_runner import DataTaskPathMap, build_path_map
from src.dalton.data_jobs.manifest import load_data_task_manifest, sync_manifest_to_db
from src.dalton.data_jobs.notification_payloads import prepare_run_outbox_image_metadata
from src.dalton.data_jobs.scheduler import (
    dispatch_pending_data_task_notifications,
    open_dedicated_lock_connection,
    try_scheduler_lock,
)
from src.dalton.database import channel_gateway as cg_db
from src.dalton.database import data_task_notifications as dtn_db
from src.dalton.llm import model_prefs as model_prefs_mod
from src.dalton.notify import channel_transport as ct_mod
from src.dalton.notify import dispatch as notify_dispatch_mod
from src.server.database.user import upsert_user_preferences

pytestmark = pytest.mark.integration

SERVICE_TOKEN = "s" * 44


async def _seed_admin_role(cur: Any, user_id: str) -> None:
    await cur.execute(
        """
        INSERT INTO dalton_user_roles (user_id, tier, granted_by, created_at, updated_at)
        VALUES (%s, 'admin', 'test', NOW(), NOW())
        ON CONFLICT (user_id) DO UPDATE
        SET tier = 'admin', updated_at = NOW()
        """,
        (user_id,),
    )
    await cur.execute(
        """
        INSERT INTO dalton_credential_holder (singleton_id, holder_user_id, updated_by, updated_at)
        VALUES (1, %s, 'test', NOW())
        ON CONFLICT (singleton_id) DO UPDATE
        SET holder_user_id = EXCLUDED.holder_user_id, updated_by = 'test', updated_at = NOW()
        """,
        (user_id,),
    )
    access_tiers_mod.reset_access_tier_caches_for_test()


async def _wait_event_or_task_fail(
    event: asyncio.Event,
    task: asyncio.Task[Any],
    label: str,
    timeout: float = 15.0,
) -> None:
    """Await ``event`` while surfacing any early ``task`` failure instead of hanging."""
    waiter = asyncio.create_task(event.wait())
    try:
        done, _ = await asyncio.wait(
            {waiter, task},
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            raise AssertionError(f"Timed out after {timeout}s waiting for {label}")
        if task in done and not event.is_set():
            exc = task.exception() if not task.cancelled() else asyncio.CancelledError()
            if exc is not None:
                raise AssertionError(f"Background task failed before {label}: {exc!r}") from exc
            raise AssertionError(f"Background task finished before {label} was signaled")
    finally:
        if not waiter.done():
            waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)

_DSN_ENV_VARS = (
    "DALTON_CHANNEL_GATEWAY_TEST_DSN",
    "DALTON_TEST_DB_DSN",
    "TEST_DATABASE_URL",
)


@pytest.fixture(scope="session", autouse=True)
def dalton_schema():
    yield


@pytest.fixture(autouse=True)
def cleanup_dalton_tables():
    yield


@pytest.fixture(autouse=True)
def _enable_multiuser_auth_mode(monkeypatch: pytest.MonkeyPatch):
    """Data-task owner resolution (`get_primary_admin_user_id`) requires multi-user auth mode."""
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    access_tiers_mod.reset_access_tier_caches_for_test()
    yield
    access_tiers_mod.reset_access_tier_caches_for_test()


@pytest_asyncio.fixture(autouse=True)
async def _preserve_credential_holder(migrated_dsn: str):
    """Snapshot the singleton `dalton_credential_holder` row before each test and restore it on teardown."""
    async with await psycopg.AsyncConnection.connect(migrated_dsn, autocommit=True) as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT holder_user_id, updated_by, updated_at
                FROM dalton_credential_holder
                WHERE singleton_id = 1
                """
            )
            original_holder = await cur.fetchone()
    try:
        yield
    finally:
        async with await psycopg.AsyncConnection.connect(migrated_dsn, autocommit=True) as conn:
            async with conn.cursor() as cur:
                if original_holder is None:
                    await cur.execute(
                        "DELETE FROM dalton_credential_holder WHERE singleton_id = 1"
                    )
                else:
                    await cur.execute(
                        """
                        INSERT INTO dalton_credential_holder (
                            singleton_id, holder_user_id, updated_by, updated_at
                        )
                        VALUES (1, %s, %s, %s)
                        ON CONFLICT (singleton_id) DO UPDATE
                        SET holder_user_id = EXCLUDED.holder_user_id,
                            updated_by = EXCLUDED.updated_by,
                            updated_at = EXCLUDED.updated_at
                        """,
                        (
                            original_holder["holder_user_id"],
                            original_holder["updated_by"],
                            original_holder["updated_at"],
                        ),
                    )
        access_tiers_mod.reset_access_tier_caches_for_test()


from tests.integration.dalton._db_guard import extract_effective_test_db_name


def _get_test_dsn() -> str:
    for var in _DSN_ENV_VARS:
        val = os.environ.get(var, "").strip()
        if val:
            try:
                extract_effective_test_db_name(val, source=var)
            except ValueError as exc:
                pytest.fail(str(exc))
            return val

    host = (os.getenv("TEST_DB_HOST") or "").strip()
    port = (os.getenv("TEST_DB_PORT") or "").strip()
    name = (os.getenv("TEST_DB_NAME") or "").strip().lstrip("/")
    missing = [
        k
        for k, v in (("TEST_DB_HOST", host), ("TEST_DB_PORT", port), ("TEST_DB_NAME", name))
        if not v
    ]
    if missing:
        pytest.fail(
            "Refusing to run integration tests without explicit test DB configuration "
            f"(missing {', '.join(missing)}; or set one of {', '.join(_DSN_ENV_VARS)}). "
            "Falling back to localhost:5432 is disabled."
        )
    if not name.endswith("_test"):
        pytest.fail(
            f"Refusing to run integration tests against non-test DB {name!r}"
        )
    user = os.getenv("TEST_DB_USER", "postgres")
    password = os.getenv("TEST_DB_PASSWORD", "postgres")
    sslmode = os.getenv("TEST_DB_SSLMODE", "prefer")
    fallback_dsn = f"postgresql://{user}:{password}@{host}:{port}/{name}?sslmode={sslmode}"
    try:
        with psycopg.connect(fallback_dsn, connect_timeout=2):
            return fallback_dsn
    except psycopg.OperationalError as exc:
        pytest.skip(
            f"None of {_DSN_ENV_VARS} is set and default test DB is unreachable ({exc})"
        )


def _run_alembic_upgrade_sync(cfg: Config, revision: str) -> None:
    command.upgrade(cfg, revision)


async def _ensure_alembic_upgraded(dsn: str) -> None:
    project_root = Path(__file__).resolve().parents[3]
    sa_url = dsn.replace("postgresql://", "postgresql+psycopg://", 1).replace("%", "%%")

    upstream_cfg = Config(str(project_root / "alembic.ini"))
    upstream_cfg.set_main_option("script_location", str(project_root / "migrations"))
    upstream_cfg.set_main_option("sqlalchemy.url", sa_url)
    upstream_heads = set(ScriptDirectory.from_config(upstream_cfg).get_heads())

    dalton_cfg = Config(str(project_root / "src" / "dalton" / "alembic.ini"))
    dalton_cfg.set_main_option(
        "script_location", str(project_root / "src" / "dalton" / "migrations")
    )
    dalton_cfg.set_main_option("sqlalchemy.url", sa_url)
    dalton_heads = set(ScriptDirectory.from_config(dalton_cfg).get_heads())

    current_up: set[str] = set()
    current_dalton: set[str] = set()
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT to_regclass('public.alembic_version')")
            r = await cur.fetchone()
            if r and r[0] is not None:
                await cur.execute("SELECT version_num FROM alembic_version")
                current_up = {str(row[0]) for row in await cur.fetchall()}

            await cur.execute("SELECT to_regclass('public.dalton_alembic_version')")
            dr = await cur.fetchone()
            if dr and dr[0] is not None:
                await cur.execute("SELECT version_num FROM dalton_alembic_version")
                current_dalton = {str(row[0]) for row in await cur.fetchall()}

    if current_up != upstream_heads:
        await asyncio.to_thread(_run_alembic_upgrade_sync, upstream_cfg, "heads")
    if not dalton_heads.issubset(current_dalton):
        await asyncio.to_thread(_run_alembic_upgrade_sync, dalton_cfg, "heads")


@pytest_asyncio.fixture(scope="session")
async def migrated_dsn() -> str:
    dsn = _get_test_dsn()
    os.environ.setdefault("BYOK_ENCRYPTION_KEY", "test-data-task-notify-enc-key-32b")
    await _ensure_alembic_upgraded(dsn)
    return dsn


def _make_png(label: str) -> bytes:
    return b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + label.encode("ascii") + b"\x00" * 24


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _make_valid_png_bytes(
    *,
    width: int = 8,
    height: int = 8,
    rgb: tuple[int, int, int] = (20, 90, 180),
) -> bytes:
    """Build a spec-compliant PNG with uncompressed deflate (`level=0`) so equal dimensions have equal byte length."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes(rgb) * width
    raw_scanlines = row * height
    idat = zlib.compress(raw_scanlines, level=0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


@pytest.mark.asyncio
async def test_authorization_gates_foreign_openid_protection_and_bounded_artifact_endpoint(
    migrated_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirements 1 & 5 against real PostgreSQL + ASGI HTTP:
    - Refuses unauthorized token, preview_only run, disabled task, disabled notify, master switch off,
      removed route, unbound Dalton Feishu identity (never reusing foreign app open_id), cross-user open_id,
      unbound group, and cross-run artifact fetch;
    - Resolves legacy single Feishu personal target strictly through `dalton_channel_identities`.
    """
    dsn = migrated_dsn
    pm_uid = f"pm-dtn-{uuid4().hex[:8]}"
    colleague_uid = f"col-dtn-{uuid4().hex[:8]}"
    prod_run_id = str(uuid4())
    preview_run_id = str(uuid4())
    other_run_id = str(uuid4())

    path_map: DataTaskPathMap = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )

    chart_bytes = _make_png("SYNTH-SB-NAV")
    expected_sha = hashlib.sha256(chart_bytes).hexdigest()

    for rid in (prod_run_id, preview_run_id, other_run_id):
        rdir = path_map.backend_run_artifacts_dir(rid)
        (rdir / "images").mkdir(parents=True, exist_ok=True)
        b_data = chart_bytes if rid != other_run_id else _make_png("OTHER-RUN-IMG")
        (rdir / "images" / "c0.png").write_bytes(b_data)
        prepared_ob = prepare_run_outbox_image_metadata(
            {
                "feishu_cards": [
                    {
                        "card": {
                            "schema": "2.0",
                            "header": {"title": {"tag": "plain_text", "content": "SoftBank NAV"}},
                            "body": {
                                "elements": [
                                    {"tag": "markdown", "content": "Synthetic body"},
                                    {"tag": "__img__", "path": "ph_0"},
                                ]
                            },
                        },
                        "images": [{"placeholder": "ph_0", "path": "images/c0.png"}],
                    }
                ]
            },
            run_artifacts_dir=rdir,
            job_key="softbank-nav-monitor",
        )
        (rdir / "outbox.json").write_text(
            json.dumps(prepared_ob),
            encoding="utf-8",
        )

    @asynccontextmanager
    async def _real_db_conn(conn: Any = None):
        if conn is not None:
            yield conn
            return
        c = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
        try:
            yield c
        finally:
            await c.close()

    async def _real_get_prefs(user_id: str) -> dict[str, Any] | None:
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as c:
            async with c.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT model_preference, other_preference FROM user_preferences WHERE user_id = %s",
                    (user_id,),
                )
                return await cur.fetchone()

    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setattr(
        roles_mod,
        "get_db_connection",
        create_autospec(roles_mod.get_db_connection, side_effect=_real_db_conn),
    )
    monkeypatch.setattr(
        dtn_db,
        "get_db_connection",
        create_autospec(dtn_db.get_db_connection, side_effect=_real_db_conn),
    )
    monkeypatch.setattr(
        cg_db,
        "get_db_connection",
        create_autospec(cg_db.get_db_connection, side_effect=_real_db_conn),
    )
    monkeypatch.setattr(
        dtn_db,
        "build_path_map",
        create_autospec(dtn_db.build_path_map, return_value=path_map),
    )
    monkeypatch.setattr(
        model_prefs_mod,
        "get_user_preferences",
        create_autospec(model_prefs_mod.get_user_preferences, side_effect=_real_get_prefs),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "get_user_tier",
        create_autospec(access_tiers_mod.get_user_tier, return_value="admin"),
    )
    monkeypatch.setattr(
        cg_db,
        "get_user_tier",
        create_autospec(cg_db.get_user_tier, return_value="admin"),
    )

    admin_conn = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
    try:
        manifest = load_data_task_manifest()
        async with admin_conn.transaction():
            await sync_manifest_to_db(admin_conn, manifest)
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_data_task_defs
                    SET enabled = TRUE, notify_enabled = TRUE
                    WHERE job_key = 'softbank-nav-monitor'
                    """
                )
                for uid in (pm_uid, colleague_uid):
                    await cur.execute(
                        """
                        INSERT INTO users (user_id, email, name, created_at, updated_at)
                        VALUES (%s, %s, %s, NOW(), NOW())
                        ON CONFLICT (user_id) DO NOTHING
                        """,
                        (uid, f"{uid}@synth.local", uid),
                    )
                await _seed_admin_role(cur, pm_uid)
                slot = datetime(2026, 11, 9, 8, 0, tzinfo=timezone.utc)
                await cur.execute(
                    """
                    INSERT INTO dalton_data_task_runs (
                        run_id, job_key, trigger_source, scheduled_slot_utc,
                        deadline_utc, status, notify_status, completed_at
                    ) VALUES
                    (%s::uuid, 'softbank-nav-monitor', 'cron', %s, %s, 'succeeded', 'pending_dispatch', NOW()),
                    (%s::uuid, 'softbank-nav-monitor', 'manual', %s, %s, 'succeeded', 'preview_only', NOW()),
                    (%s::uuid, 'softbank-nav-monitor', 'cron', %s, %s, 'succeeded', 'pending_dispatch', NOW())
                    """,
                    (
                        prod_run_id,
                        slot,
                        slot + timedelta(minutes=10),
                        preview_run_id,
                        slot + timedelta(hours=1),
                        slot + timedelta(hours=1, minutes=10),
                        other_run_id,
                        slot + timedelta(hours=2),
                        slot + timedelta(hours=2, minutes=10),
                    ),
                )
            await upsert_user_preferences(
                user_id=pm_uid,
                model_preference={
                    "dalton_notify_enabled": True,
                    "dalton_notify_targets": ["feishu:user:ou_foreign_app_legacy"],
                    "dalton_notify_routes": {
                        "data:softbank-nav-monitor": [
                            "feishu:user:ou_foreign_app_legacy",
                            "feishu:chat:oc_synth_group_1",
                        ]
                    },
                },
                conn=admin_conn,
            )

        app = FastAPI()
        app.include_router(dalton_router)
        transport = httpx.ASGITransport(app=app)
        headers = {"X-Service-Token": SERVICE_TOKEN}

        async with httpx.AsyncClient(transport=transport, base_url="http://backend.local") as client:
            # 1. Preview run is refused (never becomes live send)
            r_prev = await client.post(
                "/api/v1/dalton/channels/internal/data-task-notifications/plan",
                headers=headers,
                json={"run_id": preview_run_id, "target": "feishu:user:ou_foreign_app_legacy"},
            )
            assert r_prev.status_code == 200
            assert r_prev.json()["authorized"] is False
            assert r_prev.json()["code"] == "preview_run_forbidden"

            r_prev_art = await client.get(
                f"/api/v1/dalton/channels/internal/data-task-notifications/runs/{preview_run_id}/artifacts/card0-img0",
                headers=headers,
            )
            assert r_prev_art.status_code == 403

            # 2. Unbound Dalton Feishu identity -> refused `not_linked` (never reuses ou_foreign_app_legacy!)
            r_unlinked = await client.post(
                "/api/v1/dalton/channels/internal/data-task-notifications/plan",
                headers=headers,
                json={"run_id": prod_run_id, "target": "feishu:user:ou_foreign_app_legacy"},
            )
            assert r_unlinked.json()["authorized"] is False
            assert r_unlinked.json()["code"] == "not_linked"

            # 3. Bind PM to dedicated Dalton Feishu app (`ou_dalton_dedicated_pm`) and colleague to `ou_colleague_dalton`
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO dalton_channel_identities (user_id, platform, platform_user_id)
                    VALUES (%s, 'feishu', 'ou_dalton_dedicated_pm'),
                           (%s, 'feishu', 'ou_colleague_dalton')
                    """,
                    (pm_uid, colleague_uid),
                )

            # Legacy single personal target resolves recipient strictly to `ou_dalton_dedicated_pm`, NEVER `ou_foreign_app_legacy`
            r_remapped = await client.post(
                "/api/v1/dalton/channels/internal/data-task-notifications/plan",
                headers=headers,
                json={"run_id": prod_run_id, "target": "feishu:user:ou_foreign_app_legacy"},
            )
            remapped_body = r_remapped.json()
            assert remapped_body["authorized"] is True
            assert remapped_body["recipient_id"] == "ou_dalton_dedicated_pm"
            assert remapped_body["canonical_target_address"] == "feishu:@me"
            assert "ou_foreign_app_legacy" not in json.dumps(remapped_body["items"])

            # Cross-user open_id (`ou_colleague_dalton`) is refused even if added to routes
            await upsert_user_preferences(
                user_id=pm_uid,
                model_preference={
                    "dalton_notify_enabled": True,
                    "dalton_notify_targets": ["feishu:user:ou_colleague_dalton"],
                    "dalton_notify_routes": {
                        "data:softbank-nav-monitor": ["feishu:user:ou_colleague_dalton"]
                    },
                },
                conn=admin_conn,
            )
            r_cross = await client.post(
                "/api/v1/dalton/channels/internal/data-task-notifications/plan",
                headers=headers,
                json={"run_id": prod_run_id, "target": "feishu:user:ou_colleague_dalton"},
            )
            assert r_cross.json()["authorized"] is False
            assert r_cross.json()["code"] == "cross_user_target"

            # Restore PM target + route and verify unbound group is refused until bound in Dalton channel settings
            await upsert_user_preferences(
                user_id=pm_uid,
                model_preference={
                    "dalton_notify_enabled": True,
                    "dalton_notify_targets": ["feishu:user:ou_dalton_dedicated_pm"],
                    "dalton_notify_routes": {
                        "data:softbank-nav-monitor": [
                            "feishu:user:ou_dalton_dedicated_pm",
                            "feishu:chat:oc_synth_group_1",
                        ]
                    },
                },
                conn=admin_conn,
            )
            r_grp_unbound = await client.post(
                "/api/v1/dalton/channels/internal/data-task-notifications/plan",
                headers=headers,
                json={"run_id": prod_run_id, "target": "feishu:chat:oc_synth_group_1"},
            )
            assert r_grp_unbound.json()["authorized"] is False
            assert r_grp_unbound.json()["code"] == "not_allowed"

            # Bind group in `dalton_channel_chat_bindings` and `dalton_channel_user_settings` -> authorized!
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO dalton_channel_chat_bindings (platform, chat_address, chat_name, bound_by_user_id)
                    VALUES ('feishu', 'feishu:oc_synth_group_1', 'Synth Group', %s)
                    """,
                    (pm_uid,),
                )
                await cur.execute(
                    """
                    INSERT INTO dalton_channel_user_settings (user_id, apps)
                    VALUES (%s, %s)
                    """,
                    (
                        pm_uid,
                        Jsonb(
                            {
                                "feishu": {
                                    "chats": {
                                        "feishu:oc_synth_group_1": {"name": "Synth Group"}
                                    }
                                }
                            }
                        ),
                    ),
                )

            r_grp_ok = await client.post(
                "/api/v1/dalton/channels/internal/data-task-notifications/plan",
                headers=headers,
                json={"run_id": prod_run_id, "target": "feishu:chat:oc_synth_group_1"},
            )
            assert r_grp_ok.json()["authorized"] is True
            assert "owner_platform_user_id" not in r_grp_ok.json()
            assert r_grp_ok.json()["recipient_id"] == "oc_synth_group_1"
            assert r_grp_ok.json()["canonical_target_address"] == "feishu:oc_synth_group_1"

            # Bounded artifact read returns exact bytes, MIME, filename, and SHA-256
            r_art = await client.get(
                f"/api/v1/dalton/channels/internal/data-task-notifications/runs/{prod_run_id}/artifacts/card0-img0",
                headers=headers,
            )
            assert r_art.status_code == 200
            assert r_art.content == chart_bytes
            assert r_art.headers["content-type"] == "image/png"
            assert r_art.headers["x-artifact-sha256"] == expected_sha

            # Removing route or disabling task/notifications immediately denies authorization
            await upsert_user_preferences(
                user_id=pm_uid,
                model_preference={
                    "dalton_notify_enabled": True,
                    "dalton_notify_targets": ["feishu:user:ou_dalton_dedicated_pm"],
                    "dalton_notify_routes": {
                        "data:softbank-nav-monitor": ["feishu:user:ou_dalton_dedicated_pm"]
                    },
                },
                conn=admin_conn,
            )
            r_removed = await client.post(
                "/api/v1/dalton/channels/internal/data-task-notifications/plan",
                headers=headers,
                json={"run_id": prod_run_id, "target": "feishu:chat:oc_synth_group_1"},
            )
            assert r_removed.json()["authorized"] is False
            assert r_removed.json()["code"] == "target_not_routed"

            async with admin_conn.cursor() as cur:
                await cur.execute(
                    "UPDATE dalton_data_task_defs SET notify_enabled = FALSE WHERE job_key = 'softbank-nav-monitor'"
                )
            r_notify_off = await client.post(
                "/api/v1/dalton/channels/internal/data-task-notifications/plan",
                headers=headers,
                json={"run_id": prod_run_id, "target": "feishu:user:ou_dalton_dedicated_pm"},
            )
            assert r_notify_off.json()["authorized"] is False
            assert r_notify_off.json()["code"] == "task_notify_disabled"

            async with admin_conn.cursor() as cur:
                await cur.execute(
                    "UPDATE dalton_data_task_defs SET enabled = FALSE, notify_enabled = TRUE WHERE job_key = 'softbank-nav-monitor'"
                )
            r_task_off = await client.post(
                "/api/v1/dalton/channels/internal/data-task-notifications/plan",
                headers=headers,
                json={"run_id": prod_run_id, "target": "feishu:user:ou_dalton_dedicated_pm"},
            )
            assert r_task_off.json()["authorized"] is False
            assert r_task_off.json()["code"] == "task_disabled"
    finally:
        async with admin_conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM dalton_notify_deliveries WHERE execution_id IN (%s, %s, %s)",
                (prod_run_id, preview_run_id, other_run_id),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_deliveries WHERE run_id IN (%s, %s, %s)",
                (prod_run_id, preview_run_id, other_run_id),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_chat_bindings WHERE chat_address = 'feishu:oc_synth_group_1'"
            )
            await cur.execute(
                "DELETE FROM dalton_channel_user_settings WHERE user_id IN (%s, %s)",
                (pm_uid, colleague_uid),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_identities WHERE user_id IN (%s, %s)",
                (pm_uid, colleague_uid),
            )
            await cur.execute(
                "DELETE FROM dalton_data_task_runs WHERE run_id IN (%s::uuid, %s::uuid, %s::uuid)",
                (prod_run_id, preview_run_id, other_run_id),
            )
            await cur.execute(
                "DELETE FROM dalton_data_task_defs WHERE job_key = 'softbank-nav-monitor'"
            )
            await cur.execute(
                "DELETE FROM user_preferences WHERE user_id IN (%s, %s)",
                (pm_uid, colleague_uid),
            )
            await cur.execute(
                "DELETE FROM dalton_credential_holder WHERE holder_user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM users WHERE user_id IN (%s, %s)",
                (pm_uid, colleague_uid),
            )
        await admin_conn.close()


@pytest.mark.asyncio
async def test_concurrent_claim_multi_item_resume_and_uncertain_ledger_protection_db(
    migrated_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirements 6 & 7 against real PostgreSQL:
    - Concurrent duplicate claims on `dalton_channel_deliveries` grant `claimed` to exactly one caller;
    - Multi-item card delivery resumes from item 1 when item 0 is `sent` and item 1 failed pre-send upload;
    - `unknown` / `in_flight` items are never re-claimed, and `retry_failed_notify_deliveries` never converts
      an uncertain `pending` row (`delivery_uncertain`, `attempt_count >= 3`) to `failed`.
    """
    dsn = migrated_dsn
    pm_uid = f"pm-ledger-{uuid4().hex[:8]}"
    run_id_resume = str(uuid4())
    run_id_uncertain = str(uuid4())

    path_map = build_path_map(
        host_var_dir=tmp_path / "h_var",
        backend_var_dir=tmp_path / "b_var",
    )
    for rid in (run_id_resume, run_id_uncertain):
        rdir = path_map.backend_run_artifacts_dir(rid)
        (rdir / "images").mkdir(parents=True, exist_ok=True)
        (rdir / "images" / "0.png").write_bytes(_make_png("CARD0"))
        (rdir / "images" / "1.png").write_bytes(_make_png("CARD1"))
        prepared_two_cards = prepare_run_outbox_image_metadata(
            {
                "feishu_cards": [
                    {
                        "card": {"schema": "2.0", "body": {"elements": [{"tag": "__img__", "path": "p0"}]}},
                        "images": [{"placeholder": "p0", "path": "images/0.png"}],
                    },
                    {
                        "card": {"schema": "2.0", "body": {"elements": [{"tag": "__img__", "path": "p1"}]}},
                        "images": [{"placeholder": "p1", "path": "images/1.png"}],
                    },
                ]
            },
            run_artifacts_dir=rdir,
            job_key="tsmc-adr-premium",
        )
        (rdir / "outbox.json").write_text(
            json.dumps(prepared_two_cards),
            encoding="utf-8",
        )

    @asynccontextmanager
    async def _real_db_conn(conn: Any = None):
        if conn is not None:
            yield conn
            return
        c = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
        try:
            yield c
        finally:
            await c.close()

    async def _real_get_prefs(user_id: str) -> dict[str, Any] | None:
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as c:
            async with c.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT model_preference, other_preference FROM user_preferences WHERE user_id = %s",
                    (user_id,),
                )
                return await cur.fetchone()

    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setattr(dtn_router_mod, "load_authorized_data_task_artifact", dtn_db.load_authorized_data_task_artifact)
    for mod in (dtn_db, cg_db, notify_dispatch_mod, roles_mod):
        monkeypatch.setattr(
            mod,
            "get_db_connection",
            create_autospec(mod.get_db_connection, side_effect=_real_db_conn),
        )
    monkeypatch.setattr(
        dtn_db,
        "build_path_map",
        create_autospec(dtn_db.build_path_map, return_value=path_map),
    )
    monkeypatch.setattr(
        model_prefs_mod,
        "get_user_preferences",
        create_autospec(model_prefs_mod.get_user_preferences, side_effect=_real_get_prefs),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "get_user_tier",
        create_autospec(access_tiers_mod.get_user_tier, return_value="admin"),
    )

    admin_conn = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
    lock_conn = await open_dedicated_lock_connection(dsn)
    try:
        assert await try_scheduler_lock(lock_conn) is True
        manifest = load_data_task_manifest()
        async with admin_conn.transaction():
            await sync_manifest_to_db(admin_conn, manifest)
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    "UPDATE dalton_data_task_defs SET enabled = TRUE, notify_enabled = TRUE WHERE job_key = 'tsmc-adr-premium'"
                )
                await cur.execute(
                    """
                    INSERT INTO users (user_id, email, name, created_at, updated_at)
                    VALUES (%s, %s, 'Ledger PM', NOW(), NOW())
                    ON CONFLICT (user_id) DO NOTHING
                    """,
                    (pm_uid, f"{pm_uid}@synth.local"),
                )
                await _seed_admin_role(cur, pm_uid)
                await cur.execute(
                    """
                    INSERT INTO dalton_channel_identities (user_id, platform, platform_user_id)
                    VALUES (%s, 'feishu', 'ou_dalton_ledger_pm')
                    """,
                    (pm_uid,),
                )
                slot = datetime(2026, 11, 9, 10, 0, tzinfo=timezone.utc)
                for idx, rid in enumerate((run_id_resume, run_id_uncertain)):
                    await cur.execute(
                        """
                        INSERT INTO dalton_data_task_runs (
                            run_id, job_key, trigger_source, scheduled_slot_utc,
                            deadline_utc, status, notify_status, completed_at
                        ) VALUES (%s::uuid, 'tsmc-adr-premium', 'cron', %s, %s, 'succeeded', 'pending_dispatch', NOW())
                        """,
                        (
                            rid,
                            slot + timedelta(hours=idx),
                            slot + timedelta(hours=idx, minutes=10),
                        ),
                    )
            await upsert_user_preferences(
                user_id=pm_uid,
                model_preference={
                    "dalton_notify_enabled": True,
                    "dalton_notify_targets": ["feishu:user:ou_dalton_ledger_pm"],
                    "dalton_notify_routes": {
                        "data:tsmc-adr-premium": ["feishu:user:ou_dalton_ledger_pm"]
                    },
                },
                conn=admin_conn,
            )

        plan_res = await dtn_db.authorize_data_task_notification_plan(
            run_id=run_id_resume,
            target="feishu:user:ou_dalton_ledger_pm",
            path_map=path_map,
        )
        assert plan_res["authorized"] is True
        key0 = plan_res["items"][0]["delivery_key"]
        key1 = plan_res["items"][1]["delivery_key"]

        # 1. Two concurrent I-6 claims on key0 serialize via advisory lock: one gets `claimed`, one gets `in_flight_or_unknown`
        c_a, c_b = await asyncio.gather(
            cg_db.authorize_and_claim_delivery(
                delivery_key=key0,
                kind="data_task",
                run_id=run_id_resume,
                target="feishu:user:ou_dalton_ledger_pm",
                platform="feishu",
                has_non_empty_text=True,
                total_chunks=1,
            ),
            cg_db.authorize_and_claim_delivery(
                delivery_key=key0,
                kind="data_task",
                run_id=run_id_resume,
                target="feishu:user:ou_dalton_ledger_pm",
                platform="feishu",
                has_non_empty_text=True,
                total_chunks=1,
            ),
        )
        assert sorted([c_a["claim_status"], c_b["claim_status"]]) == [
            "claimed",
            "in_flight_or_unknown",
        ]

        # Complete item 0 as `sent`, claim item 1 and fail pre-send upload (`status='failed'`)
        await cg_db.update_delivery_progress(
            delivery_key=key0,
            sent_chunks=1,
            total_chunks=1,
            platform_message_ids=["om_card_0"],
            status="sent",
        )
        c1_first = await cg_db.authorize_and_claim_delivery(
            delivery_key=key1,
            kind="data_task",
            run_id=run_id_resume,
            target="feishu:user:ou_dalton_ledger_pm",
            platform="feishu",
            has_non_empty_text=True,
            total_chunks=1,
        )
        assert c1_first["claim_status"] == "claimed"
        await cg_db.update_delivery_progress(
            delivery_key=key1,
            sent_chunks=0,
            total_chunks=1,
            status="failed",
            error_code="upload_failed",
        )

        # 2. Retry on run_id_resume: key0 returns `already_completed` (`sent`), key1 is re-claimable!
        c0_retry = await cg_db.authorize_and_claim_delivery(
            delivery_key=key0,
            kind="data_task",
            run_id=run_id_resume,
            target="feishu:user:ou_dalton_ledger_pm",
            platform="feishu",
            has_non_empty_text=True,
            total_chunks=1,
        )
        c1_retry = await cg_db.authorize_and_claim_delivery(
            delivery_key=key1,
            kind="data_task",
            run_id=run_id_resume,
            target="feishu:user:ou_dalton_ledger_pm",
            platform="feishu",
            has_non_empty_text=True,
            total_chunks=1,
        )
        assert c0_retry["claim_status"] == "already_completed"
        assert c0_retry["status"] == "sent"
        assert c1_retry["claim_status"] == "claimed"
        await cg_db.update_delivery_progress(
            delivery_key=key1,
            sent_chunks=1,
            total_chunks=1,
            platform_message_ids=["om_card_1"],
            status="sent",
        )

        # 3. Uncertain send on run_id_uncertain: gateway timeout leaves dalton_channel_deliveries `unknown`
        #    and dalton_notify_deliveries `pending` (`error_code='delivery_uncertain'`). Even at attempt_count=3
        #    and stale updated_at, `retry_failed_notify_deliveries` NEVER converts it to `failed`!
        plan_unc = await dtn_db.authorize_data_task_notification_plan(
            run_id=run_id_uncertain,
            target="feishu:user:ou_dalton_ledger_pm",
            path_map=path_map,
        )
        ukey0 = plan_unc["items"][0]["delivery_key"]
        uclaim = await cg_db.authorize_and_claim_delivery(
            delivery_key=ukey0,
            kind="data_task",
            run_id=run_id_uncertain,
            target="feishu:user:ou_dalton_ledger_pm",
            platform="feishu",
            has_non_empty_text=True,
            total_chunks=1,
        )
        assert uclaim["claim_status"] == "claimed"
        # Simulate gateway restart marking in_flight -> unknown
        await cg_db.recover_channel_state(mode="startup")

        uclaim_after_restart = await cg_db.authorize_and_claim_delivery(
            delivery_key=ukey0,
            kind="data_task",
            run_id=run_id_uncertain,
            target="feishu:user:ou_dalton_ledger_pm",
            platform="feishu",
            has_non_empty_text=True,
            total_chunks=1,
        )
        assert uclaim_after_restart["claim_status"] == "in_flight_or_unknown"
        assert uclaim_after_restart["status"] == "unknown"

        async def _fake_gw_transport(
            targets: Any,
            text: str = "",
            card: dict[str, Any] | None = None,
            *,
            images: list[dict[str, Any]] | None = None,
            run_id: str | None = None,
            gateway_url: str | None = None,
            service_token: str | None = None,
            timeout_s: float | None = None,
            http_client: httpx.AsyncClient | None = None,
        ) -> dict[str, Any]:
            _ = (text, card, images, gateway_url, service_token, timeout_s, http_client)
            t = targets[0]
            if run_id == run_id_uncertain:
                return {
                    "ok": False,
                    "status": "unknown",
                    "uncertain": True,
                    "status_code": 200,
                    "error_code": "in_flight",
                    "results": [{"target": t, "ok": False, "status": "unknown", "uncertain": True, "error_code": "in_flight"}],
                }
            return {
                "ok": True,
                "status": "sent",
                "uncertain": False,
                "status_code": 200,
                "results": [{"target": t, "ok": True, "status": "sent"}],
            }

        gw_double = create_autospec(ct_mod.post_data_task_gateway_notify, side_effect=_fake_gw_transport)
        outcomes = await dispatch_pending_data_task_notifications(
            admin_conn,
            lock_conn=lock_conn,
            path_map=path_map,
            post_notify_fn=gw_double,
        )
        assert dict(outcomes) == {
            run_id_resume: "dispatched",
            run_id_uncertain: "pending_dispatch",
        }

        # Age uncertain row past stale_pending_minutes and set attempt_count = 3 -> must NOT become `failed`!
        async with admin_conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE dalton_notify_deliveries
                SET attempt_count = 3,
                    updated_at = NOW() - INTERVAL '30 minutes'
                WHERE execution_id = %s
                """,
                (run_id_uncertain,),
            )

        await notify_dispatch_mod.retry_failed_notify_deliveries(
            data_task_notify_fn=gw_double,
            max_attempts=3,
            stale_pending_minutes=10,
        )

        async with admin_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT status, error_code
                FROM dalton_notify_deliveries
                WHERE execution_id = %s
                """,
                (run_id_uncertain,),
            )
            unc_notify_row = await cur.fetchone()
        assert unc_notify_row is not None
        assert unc_notify_row["status"] == "pending"
        assert unc_notify_row["error_code"] == "in_flight"
    finally:
        await lock_conn.close()
        async with admin_conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM dalton_notify_deliveries WHERE execution_id IN (%s, %s)",
                (run_id_resume, run_id_uncertain),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_deliveries WHERE run_id IN (%s, %s)",
                (run_id_resume, run_id_uncertain),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_identities WHERE user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM dalton_data_task_runs WHERE run_id IN (%s::uuid, %s::uuid)",
                (run_id_resume, run_id_uncertain),
            )
            await cur.execute(
                "DELETE FROM dalton_data_task_defs WHERE job_key = 'tsmc-adr-premium'"
            )
            await cur.execute(
                "DELETE FROM user_preferences WHERE user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM dalton_credential_holder WHERE holder_user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM users WHERE user_id = %s",
                (pm_uid,),
            )
        await admin_conn.close()




@pytest.mark.asyncio
async def test_unbound_admin_group_delivery_workspace_gate_and_real_vault_startup_db(
    migrated_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Group authorization and Vault startup credentials against real PostgreSQL + ASGI HTTP:
    - Primary administrator with zero `dalton_channel_identities` and zero `dalton_channel_inbound_events`
      saves group settings via `update_user_channel_settings` (`I-5`), obtains an authorized group plan
      omitting `owner_platform_user_id`, and claims/completes `dalton_channel_deliveries` (`I-6`/`I-7`);
    - Personal DM targets for that unbound administrator remain denied (`not_linked`);
    - Group bound to an inaccessible workspace is denied (`not_allowed`);
    - Internal Vault startup endpoint decrypts only the primary administrator's two dedicated Feishu keys
      from real `user_vault_secrets` (`pgcrypto`) and reflects rotated values on subsequent startup reads.
    """
    from src.server.database import user_vault_secrets as vault_db

    dsn = migrated_dsn
    pm_uid = f"pm-r2-unbound-{uuid4().hex[:8]}"
    other_uid = f"other-r2-{uuid4().hex[:8]}"
    prod_run_id = str(uuid4())
    inaccessible_ws_id = str(uuid4())

    synth_app_id = "cli_synth_r2_pg_app"
    synth_secret_v1 = "sec_synth_r2_pg_secret_v1"
    synth_secret_v2 = "sec_synth_r2_pg_secret_v2"

    path_map = build_path_map(
        host_var_dir=tmp_path / "r2_h_var",
        backend_var_dir=tmp_path / "r2_b_var",
    )
    rdir = path_map.backend_run_artifacts_dir(prod_run_id)
    (rdir / "images").mkdir(parents=True, exist_ok=True)
    (rdir / "images" / "c0.png").write_bytes(_make_png("R2-GROUP-CARD"))
    prepared_r2_ob = prepare_run_outbox_image_metadata(
        {
            "feishu_cards": [
                {
                    "card": {
                        "schema": "2.0",
                        "body": {"elements": [{"tag": "__img__", "path": "ph0"}]},
                    },
                    "images": [{"placeholder": "ph0", "path": "images/c0.png"}],
                }
            ]
        },
        run_artifacts_dir=rdir,
        job_key="softbank-nav-monitor",
    )
    (rdir / "outbox.json").write_text(
        json.dumps(prepared_r2_ob),
        encoding="utf-8",
    )

    @asynccontextmanager
    async def _real_db_conn(conn: Any = None):
        if conn is not None:
            yield conn
            return
        c = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
        try:
            yield c
        finally:
            await c.close()

    async def _real_get_prefs(user_id: str) -> dict[str, Any] | None:
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as c:
            async with c.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT model_preference, other_preference FROM user_preferences WHERE user_id = %s",
                    (user_id,),
                )
                return await cur.fetchone()

    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("DALTON_COLLEAGUE_DISPATCH_ENABLED", "false")
    for mod in (dtn_db, cg_db, vault_db, roles_mod):
        monkeypatch.setattr(
            mod,
            "get_db_connection",
            create_autospec(mod.get_db_connection, side_effect=_real_db_conn),
        )
    monkeypatch.setattr(
        dtn_db,
        "build_path_map",
        create_autospec(dtn_db.build_path_map, return_value=path_map),
    )
    monkeypatch.setattr(
        model_prefs_mod,
        "get_user_preferences",
        create_autospec(model_prefs_mod.get_user_preferences, side_effect=_real_get_prefs),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "get_user_tier",
        create_autospec(access_tiers_mod.get_user_tier, return_value="admin"),
    )
    monkeypatch.setattr(
        cg_db,
        "get_user_tier",
        create_autospec(cg_db.get_user_tier, return_value="admin"),
    )

    admin_conn = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
    try:
        manifest = load_data_task_manifest()
        async with admin_conn.transaction():
            await sync_manifest_to_db(admin_conn, manifest)
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_data_task_defs
                    SET enabled = TRUE, notify_enabled = TRUE
                    WHERE job_key = 'softbank-nav-monitor'
                    """
                )
                for uid in (pm_uid, other_uid):
                    await cur.execute(
                        """
                        INSERT INTO users (user_id, email, name, created_at, updated_at)
                        VALUES (%s, %s, %s, NOW(), NOW())
                        ON CONFLICT (user_id) DO NOTHING
                        """,
                        (uid, f"{uid}@synth.local", uid),
                    )
                await _seed_admin_role(cur, pm_uid)
                await cur.execute(
                    """
                    INSERT INTO workspaces (workspace_id, user_id, name, status, created_at, updated_at)
                    VALUES (%s::uuid, %s, 'Other Private WS', 'stopped', NOW(), NOW())
                    """,
                    (inaccessible_ws_id, other_uid),
                )
                slot = datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc)
                await cur.execute(
                    """
                    INSERT INTO dalton_data_task_runs (
                        run_id, job_key, trigger_source, scheduled_slot_utc,
                        deadline_utc, status, notify_status, completed_at
                    ) VALUES (
                        %s::uuid, 'softbank-nav-monitor', 'cron', %s, %s,
                        'succeeded', 'pending_dispatch', NOW()
                    )
                    """,
                    (prod_run_id, slot, slot + timedelta(minutes=10)),
                )
            await upsert_user_preferences(
                user_id=pm_uid,
                model_preference={
                    "dalton_notify_enabled": True,
                    "dalton_notify_targets": [],
                    "dalton_notify_routes": {
                        "data:softbank-nav-monitor": [
                            "feishu:chat:oc_synth_admin_only",
                            "feishu:chat:oc_synth_denied_ws",
                        ]
                    },
                },
                conn=admin_conn,
            )

        # Save explicit group settings as admin via `update_user_channel_settings` WITHOUT any personal binding or inbound event
        saved_settings = await cg_db.update_user_channel_settings(
            user_id=pm_uid,
            version="v1",
            settings={
                "feishu": {
                    "preferred": None,
                    "chats": {
                        "feishu:oc_synth_admin_only": {
                            "name": "Synth Admin Group",
                            "workspace_id": None,
                        }
                    },
                    "automation_output": {},
                    "agent_messages": {
                        "enabled": True,
                        "allowed": ["feishu:oc_synth_admin_only"],
                    },
                }
            },
        )
        assert saved_settings["version"] == "v2"

        # Insert a group bound to `other_uid`'s inaccessible workspace to verify workspace write check
        async with admin_conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO dalton_channel_chat_bindings (platform, chat_address, chat_name, workspace_id, bound_by_user_id)
                VALUES ('feishu', 'feishu:oc_synth_denied_ws', 'Denied WS Group', %s::uuid, %s)
                """,
                (inaccessible_ws_id, other_uid),
            )
            await cur.execute(
                """
                UPDATE dalton_channel_user_settings
                SET apps = jsonb_set(
                    apps,
                    '{feishu,chats,feishu:oc_synth_denied_ws}',
                    %s::jsonb
                )
                WHERE user_id = %s
                """,
                (
                    json.dumps({"name": "Denied WS Group", "workspace_id": inaccessible_ws_id}),
                    pm_uid,
                ),
            )

        app = FastAPI()
        app.include_router(dalton_router)
        transport = httpx.ASGITransport(app=app)
        headers = {"X-Service-Token": SERVICE_TOKEN}

        async with httpx.AsyncClient(transport=transport, base_url="http://backend.local") as client:
            # 1. Group target succeeds without personal binding; `owner_platform_user_id` is omitted
            r_grp = await client.post(
                "/api/v1/dalton/channels/internal/data-task-notifications/plan",
                headers=headers,
                json={"run_id": prod_run_id, "target": "feishu:chat:oc_synth_admin_only"},
            )
            assert r_grp.status_code == 200
            grp_data = r_grp.json()
            assert grp_data["authorized"] is True
            assert grp_data["owner_user_id"] == pm_uid
            assert "owner_platform_user_id" not in grp_data
            assert grp_data["target_kind"] == "group"
            assert grp_data["canonical_target_address"] == "feishu:oc_synth_admin_only"
            assert grp_data["recipient_id"] == "oc_synth_admin_only"
            d_key = grp_data["items"][0]["delivery_key"]
            assert d_key == f"data_task:{prod_run_id}:feishu:oc_synth_admin_only:item:0"

            # 2. Group bound to inaccessible workspace is denied (`not_allowed`)
            r_denied_ws = await client.post(
                "/api/v1/dalton/channels/internal/data-task-notifications/plan",
                headers=headers,
                json={"run_id": prod_run_id, "target": "feishu:chat:oc_synth_denied_ws"},
            )
            assert r_denied_ws.json()["authorized"] is False
            assert r_denied_ws.json()["code"] == "not_allowed"

            # 3. Personal DM target for the same unbound administrator remains denied (`not_linked`)
            await upsert_user_preferences(
                user_id=pm_uid,
                model_preference={
                    "dalton_notify_enabled": True,
                    "dalton_notify_targets": ["feishu:user:ou_synth_unbound"],
                    "dalton_notify_routes": {
                        "data:softbank-nav-monitor": [
                            "feishu:user:ou_synth_unbound",
                            "feishu:chat:oc_synth_admin_only",
                        ]
                    },
                },
                conn=admin_conn,
            )
            r_dm = await client.post(
                "/api/v1/dalton/channels/internal/data-task-notifications/plan",
                headers=headers,
                json={"run_id": prod_run_id, "target": "feishu:user:ou_synth_unbound"},
            )
            assert r_dm.json()["authorized"] is False
            assert r_dm.json()["code"] == "not_linked"

            # 4. I-6 claim + I-7 completion for the unbound admin's group target succeeds cleanly
            r_claim = await client.post(
                "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
                headers=headers,
                json={
                    "delivery_key": d_key,
                    "kind": "data_task",
                    "run_id": prod_run_id,
                    "target": "feishu:chat:oc_synth_admin_only",
                    "platform": "feishu",
                    "has_non_empty_text": True,
                    "total_chunks": 1,
                },
            )
            assert r_claim.status_code == 200
            assert r_claim.json()["claim_status"] == "claimed"
            assert r_claim.json()["recipient_id"] == "oc_synth_admin_only"
            assert r_claim.json()["target_address"] == "feishu:oc_synth_admin_only"

            r_prog = await client.post(
                "/api/v1/dalton/channels/internal/deliveries/progress",
                headers=headers,
                json={
                    "delivery_key": d_key,
                    "sent_chunks": 1,
                    "total_chunks": 1,
                    "platform_message_ids": ["om_synth_grp_msg_1"],
                    "status": "sent",
                },
            )
            assert r_prog.status_code == 200
            assert r_prog.json()["status"] == "sent"

            # Confirm zero personal identity rows and zero inbound events were ever created
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    "SELECT COUNT(*) FROM dalton_channel_identities WHERE user_id = %s",
                    (pm_uid,),
                )
                assert (await cur.fetchone())[0] == 0
                await cur.execute(
                    "SELECT COUNT(*) FROM dalton_channel_inbound_events WHERE dalton_user_id = %s",
                    (pm_uid,),
                )
                assert (await cur.fetchone())[0] == 0

            # 5. Post-d068 Feishu startup credentials: `/feishu-credentials` reads from `deployment_settings`
            #    via the active deployment credential snapshot (`pgp_sym_encrypt` / `pgp_sym_decrypt`), NOT `user_vault_secrets`
            from src.dalton.deployment_credentials.snapshot import (
                build_snapshot,
                reset_active_snapshot_for_test,
                set_active_snapshot,
            )
            from src.dalton.deployment_credentials.store import read_settings_snapshot
            from src.server.database.encryption import get_encryption_key
            from src.server.services.setup_settings import environment as setup_env
            from src.server.services.setup_settings.catalog import key_specs

            monkeypatch.delenv("DALTON_FEISHU_APP_ID", raising=False)
            monkeypatch.delenv("DALTON_FEISHU_APP_SECRET", raising=False)
            monkeypatch.setattr(setup_env, "_at_start", None)
            key_specs.cache_clear()
            reset_active_snapshot_for_test()

            vault_ep = "/api/v1/dalton/channels/internal/data-task-notifications/feishu-credentials"
            r_vault_empty = await client.post(vault_ep, headers=headers, json={})
            assert r_vault_empty.status_code == 503
            assert r_vault_empty.headers.get("cache-control") == "no-store"
            assert r_vault_empty.json()["code"] == "vault_credentials_missing"
            assert r_vault_empty.json()["missing"] == [
                "DALTON_FEISHU_APP_ID",
                "DALTON_FEISHU_APP_SECRET",
            ]

            # Vault-only entries are no longer served by `/feishu-credentials` after d068.
            await vault_db.create_user_secret(pm_uid, "DALTON_FEISHU_APP_ID", synth_app_id)
            await vault_db.create_user_secret(pm_uid, "DALTON_FEISHU_APP_SECRET", synth_secret_v1)
            await vault_db.create_user_secret(pm_uid, "UNRELATED_VAULT_TOKEN", "unrelated_secret_val")
            await vault_db.create_user_secret(other_uid, "DALTON_FEISHU_APP_SECRET", "other_user_secret")
            r_vault_only = await client.post(vault_ep, headers=headers, json={})
            assert r_vault_only.status_code == 503
            assert r_vault_only.json()["code"] == "vault_credentials_missing"

            enc_key = get_encryption_key()
            async with admin_conn.cursor() as cur:
                for key_name, plaintext in (
                    ("DALTON_FEISHU_APP_ID", synth_app_id),
                    ("DALTON_FEISHU_APP_SECRET", synth_secret_v1),
                ):
                    await cur.execute(
                        """
                        INSERT INTO deployment_settings (name, value, updated_at)
                        VALUES (%s, pgp_sym_encrypt(%s, %s), NOW())
                        ON CONFLICT (name) DO UPDATE
                        SET value = EXCLUDED.value, updated_at = NOW()
                        """,
                        (key_name, plaintext, enc_key),
                    )
            rev_v1, vals_v1 = await read_settings_snapshot(conn=admin_conn)
            set_active_snapshot(build_snapshot(rev_v1, vals_v1))

            r_vault_v1 = await client.post(vault_ep, headers=headers, json={})
            assert r_vault_v1.status_code == 200
            assert r_vault_v1.headers.get("cache-control") == "no-store"
            assert r_vault_v1.json() == {
                "credentials": {
                    "DALTON_FEISHU_APP_ID": synth_app_id,
                    "DALTON_FEISHU_APP_SECRET": synth_secret_v1,
                }
            }

            async with admin_conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE deployment_settings
                    SET value = pgp_sym_encrypt(%s, %s), updated_at = NOW()
                    WHERE name = 'DALTON_FEISHU_APP_SECRET'
                    """,
                    (synth_secret_v2, enc_key),
                )
            rev_v2, vals_v2 = await read_settings_snapshot(conn=admin_conn)
            set_active_snapshot(build_snapshot(rev_v2 + 1, vals_v2))

            r_vault_v2 = await client.post(vault_ep, headers=headers, json={})
            assert r_vault_v2.status_code == 200
            assert r_vault_v2.json()["credentials"]["DALTON_FEISHU_APP_SECRET"] == synth_secret_v2
    finally:
        from src.dalton.deployment_credentials.snapshot import reset_active_snapshot_for_test

        reset_active_snapshot_for_test()
        async with admin_conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM deployment_settings WHERE name IN ('DALTON_FEISHU_APP_ID', 'DALTON_FEISHU_APP_SECRET')"
            )
            await cur.execute(
                "DELETE FROM user_vault_secrets WHERE user_id IN (%s, %s)",
                (pm_uid, other_uid),
            )
            await cur.execute(
                "DELETE FROM dalton_notify_deliveries WHERE execution_id = %s",
                (prod_run_id,),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_deliveries WHERE run_id = %s",
                (prod_run_id,),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_chat_bindings WHERE chat_address IN ('feishu:oc_synth_admin_only', 'feishu:oc_synth_denied_ws')"
            )
            await cur.execute(
                "DELETE FROM dalton_channel_user_settings WHERE user_id IN (%s, %s)",
                (pm_uid, other_uid),
            )
            await cur.execute(
                "DELETE FROM dalton_data_task_runs WHERE run_id = %s::uuid",
                (prod_run_id,),
            )
            await cur.execute(
                "DELETE FROM dalton_data_task_defs WHERE job_key = 'softbank-nav-monitor'"
            )
            await cur.execute(
                "DELETE FROM workspaces WHERE workspace_id = %s::uuid",
                (inaccessible_ws_id,),
            )
            await cur.execute(
                "DELETE FROM user_preferences WHERE user_id IN (%s, %s)",
                (pm_uid, other_uid),
            )
            await cur.execute(
                "DELETE FROM dalton_credential_holder WHERE holder_user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM users WHERE user_id IN (%s, %s)",
                (pm_uid, other_uid),
            )
        await admin_conn.close()


@pytest.mark.asyncio
async def test_read_only_reconciliation_exhausted_uncertain_fairness_and_multi_item_matching_db(
    migrated_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read-only reconciliation and retry queue fairness against real PostgreSQL:
    - Third-attempt (`attempt_count=3`) lost response (`pending`, `delivery_uncertain`) reconciles read-only to `sent`
      once all expected items in `dalton_channel_deliveries` are durably `sent`, without send/claim calls or attempt resets;
    - Mixed multi-item states (`sent` + `in_flight`/`unknown`/`partial`/missing) and mismatched recipient/user/run records
      never mark the outer delivery `sent`;
    - Six (`>= 5`) older exhausted uncertain entries do not starve a newer retryable `failed` entry (`limit=5`), while a
      late durable `sent` item update on one of those exhausted uncertain entries reconciles on the next pass;
    - Repeated and concurrent reconciliation (`asyncio.gather`) are idempotent, and DB read errors leave state intact.
    """
    dsn = migrated_dsn
    pm_uid = f"pm-r4-reconcile-{uuid4().hex[:8]}"
    other_uid = f"other-r4-reconcile-{uuid4().hex[:8]}"
    run_3rd = str(uuid4())
    run_conc = str(uuid4())
    run_other = str(uuid4())
    run_ambiguous = str(uuid4())
    retry_run_id = str(uuid4())
    ordinary_exhausted_exec_id = f"ord-exh-{uuid4().hex[:8]}"
    ordinary_retry_exec_id = f"ord-ret-{uuid4().hex[:8]}"
    exhausted_uncertain_runs = [str(uuid4()) for _ in range(6)]
    all_run_ids = [run_3rd, run_conc, run_other, run_ambiguous, retry_run_id, *exhausted_uncertain_runs]
    all_notify_exec_ids = [*all_run_ids, ordinary_exhausted_exec_id, ordinary_retry_exec_id]

    @asynccontextmanager
    async def _real_db_conn(conn: Any = None):
        if conn is not None:
            yield conn
            return
        c = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
        try:
            yield c
        finally:
            await c.close()

    async def _real_get_prefs(user_id: str) -> dict[str, Any] | None:
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as c:
            async with c.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT model_preference, other_preference FROM user_preferences WHERE user_id = %s",
                    (user_id,),
                )
                return await cur.fetchone()

    connection_factory = dtn_db.get_db_connection
    monkeypatch.setattr(
        roles_mod,
        "get_db_connection",
        create_autospec(roles_mod.get_db_connection, side_effect=_real_db_conn),
    )
    monkeypatch.setattr(
        dtn_db,
        "get_db_connection",
        create_autospec(dtn_db.get_db_connection, side_effect=_real_db_conn),
    )
    monkeypatch.setattr(
        cg_db,
        "get_db_connection",
        create_autospec(cg_db.get_db_connection, side_effect=_real_db_conn),
    )
    monkeypatch.setattr(
        notify_dispatch_mod,
        "get_db_connection",
        create_autospec(notify_dispatch_mod.get_db_connection, side_effect=_real_db_conn),
    )
    monkeypatch.setattr(
        model_prefs_mod,
        "get_user_preferences",
        create_autospec(model_prefs_mod.get_user_preferences, side_effect=_real_get_prefs),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "get_user_tier",
        create_autospec(access_tiers_mod.get_user_tier, return_value="admin"),
    )

    observed_send_run_ids: list[str] = []

    async def _fake_gw_send(
        targets: Any,
        text: str = "",
        card: dict[str, Any] | None = None,
        *,
        images: list[dict[str, Any]] | None = None,
        run_id: str | None = None,
        gateway_url: str | None = None,
        service_token: str | None = None,
        timeout_s: float | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        _ = (text, card, images, gateway_url, service_token, timeout_s, http_client)
        observed_send_run_ids.append(str(run_id or ""))
        return {
            "ok": True,
            "status": "sent",
            "uncertain": False,
            "status_code": 200,
            "results": [{"target": targets[0], "ok": True, "status": "sent"}],
        }

    gw_spy = create_autospec(ct_mod.post_data_task_gateway_notify, side_effect=_fake_gw_send)
    claim_spy = create_autospec(
        cg_db.authorize_and_claim_delivery,
        wraps=cg_db.authorize_and_claim_delivery,
    )
    monkeypatch.setattr(cg_db, "authorize_and_claim_delivery", claim_spy)

    admin_conn = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
    try:
        manifest = load_data_task_manifest()
        slot_base = datetime(2026, 11, 10, 6, 0, tzinfo=timezone.utc)
        two_card_payload = {
            "route_key": "data:tsmc-adr-premium",
            "automation_id": "data:tsmc-adr-premium",
            "job_key": "tsmc-adr-premium",
            "expected_item_count": 2,
            "reconcile_platform": "feishu",
            "reconcile_recipient_id": "ou_r4_pm",
            "reconcile_canonical_target": "feishu:@me",
            "feishu_cards": [
                {"card": {"schema": "2.0", "body": {"elements": [{"tag": "hr"}]}}},
                {"card": {"schema": "2.0", "body": {"elements": [{"tag": "hr"}]}}},
            ],
        }
        one_card_payload = {
            "route_key": "data:tsmc-adr-premium",
            "automation_id": "data:tsmc-adr-premium",
            "job_key": "tsmc-adr-premium",
            "expected_item_count": 1,
            "reconcile_platform": "feishu",
            "reconcile_recipient_id": "ou_r4_pm",
            "reconcile_canonical_target": "feishu:@me",
            "feishu_cards": [
                {"card": {"schema": "2.0", "body": {"elements": [{"tag": "hr"}]}}},
            ],
        }

        async with admin_conn.transaction():
            await sync_manifest_to_db(admin_conn, manifest)
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_data_task_defs
                    SET enabled = TRUE, notify_enabled = TRUE
                    WHERE job_key = 'tsmc-adr-premium'
                    """
                )
                for uid in (pm_uid, other_uid):
                    await cur.execute(
                        """
                        INSERT INTO users (user_id, email, name, created_at, updated_at)
                        VALUES (%s, %s, %s, NOW(), NOW())
                        ON CONFLICT (user_id) DO NOTHING
                        """,
                        (uid, f"{uid}@synth.local", uid),
                    )
                await _seed_admin_role(cur, pm_uid)
                await cur.execute(
                    """
                    INSERT INTO dalton_channel_identities (user_id, platform, platform_user_id)
                    VALUES (%s, 'feishu', 'ou_r4_pm'),
                           (%s, 'feishu', 'ou_r4_other')
                    """,
                    (pm_uid, other_uid),
                )
                for idx, rid in enumerate(all_run_ids):
                    r_slot = slot_base + timedelta(minutes=idx * 5)
                    await cur.execute(
                        """
                        INSERT INTO dalton_data_task_runs (
                            run_id, job_key, trigger_source, scheduled_slot_utc,
                            deadline_utc, status, notify_status, completed_at
                        )
                        VALUES (%s::uuid, 'tsmc-adr-premium', 'cron', %s, %s, 'succeeded', 'pending_dispatch', NOW())
                        """,
                        (rid, r_slot, r_slot + timedelta(minutes=10)),
                    )

            await upsert_user_preferences(
                user_id=pm_uid,
                model_preference={
                    "dalton_notify_enabled": True,
                    "dalton_notify_targets": ["feishu:user:ou_r4_pm"],
                    "dalton_notify_routes": {"data:tsmc-adr-premium": ["feishu:user:ou_r4_pm"]},
                },
                conn=admin_conn,
            )

        # ---------------------------------------------------------------------
        # 1. Third-attempt lost response + mixed multi-item states + mismatched records + late completion
        # ---------------------------------------------------------------------
        k0_3rd = dtn_db.build_data_task_item_delivery_key(
            run_id=run_3rd,
            platform="feishu",
            recipient_id="ou_r4_pm",
            item_index=0,
        )
        k1_3rd = dtn_db.build_data_task_item_delivery_key(
            run_id=run_3rd,
            platform="feishu",
            recipient_id="ou_r4_pm",
            item_index=1,
        )
        async with admin_conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO dalton_notify_deliveries (
                    delivery_id, execution_id, automation_id, user_id, channel, target,
                    status, attempt_count, error_code, payload_json,
                    created_at, updated_at
                )
                VALUES (%s, %s, 'data:tsmc-adr-premium', %s, 'feishu', 'feishu:@me',
                        'pending', 3, 'delivery_uncertain', %s,
                        NOW() - INTERVAL '45 minutes', NOW() - INTERVAL '45 minutes')
                """,
                (
                    str(uuid4()),
                    run_3rd,
                    pm_uid,
                    Jsonb({**two_card_payload, "reconcile_delivery_keys": [k0_3rd, k1_3rd]}),
                ),
            )
            # Item 0 is `sent`; Item 1 is still `in_flight` (mixed multi-item state).
            # Also insert decoy `sent` rows for another run, another user, and another target!
            await cur.execute(
                """
                INSERT INTO dalton_channel_deliveries (
                    delivery_key, kind, user_id, run_id, execution_id,
                    is_current, has_non_empty_text, platform, target_address,
                    status, total_chunks, sent_chunks, created_at, updated_at
                )
                VALUES
                (%s, 'data_task', %s, %s, %s::uuid, FALSE, TRUE, 'feishu', 'feishu:@me', 'sent', 1, 1, NOW(), NOW()),
                (%s, 'data_task', %s, %s, %s::uuid, FALSE, TRUE, 'feishu', 'feishu:@me', 'in_flight', 1, 0, NOW(), NOW()),
                (%s, 'data_task', %s, %s, %s::uuid, FALSE, TRUE, 'feishu', 'feishu:@me', 'sent', 1, 1, NOW(), NOW()),
                (%s, 'data_task', %s, %s, %s::uuid, FALSE, TRUE, 'feishu', 'feishu:oc_wrong', 'sent', 1, 1, NOW(), NOW())
                """,
                (
                    k0_3rd,
                    pm_uid,
                    run_3rd,
                    run_3rd,
                    k1_3rd,
                    pm_uid,
                    run_3rd,
                    run_3rd,
                    dtn_db.build_data_task_item_delivery_key(
                        run_id=run_other,
                        platform="feishu",
                        recipient_id="ou_r4_pm",
                        item_index=1,
                    ),
                    pm_uid,
                    run_other,
                    run_other,
                    dtn_db.build_data_task_item_delivery_key(
                        run_id=run_3rd,
                        platform="feishu",
                        recipient_id="ou_r4_other",
                        item_index=1,
                    ),
                    other_uid,
                    run_3rd,
                    run_3rd,
                ),
            )

        for non_sent_status in ("in_flight", "unknown", "partial", "failed"):
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    "UPDATE dalton_channel_deliveries SET status = %s WHERE delivery_key = %s",
                    (non_sent_status, k1_3rd),
                )
            await notify_dispatch_mod.retry_failed_notify_deliveries(
                limit=5,
                max_attempts=3,
                stale_pending_minutes=10,
                data_task_notify_fn=gw_spy,
            )
            async with admin_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT status, attempt_count, error_code FROM dalton_notify_deliveries WHERE execution_id = %s",
                    (run_3rd,),
                )
                r_mid = await cur.fetchone()
            assert r_mid == {
                "status": "pending",
                "attempt_count": 3,
                "error_code": "delivery_uncertain",
            }
            assert observed_send_run_ids == []
            assert claim_spy.call_count == 0

        # Missing second item record -> also remains unresolved
        async with admin_conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM dalton_channel_deliveries WHERE delivery_key = %s",
                (k1_3rd,),
            )
        await notify_dispatch_mod.retry_failed_notify_deliveries(
            limit=5,
            max_attempts=3,
            stale_pending_minutes=10,
            data_task_notify_fn=gw_spy,
        )
        async with admin_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT status, attempt_count FROM dalton_notify_deliveries WHERE execution_id = %s",
                (run_3rd,),
            )
            assert await cur.fetchone() == {"status": "pending", "attempt_count": 3}

        # User unlinks `ou_r4_pm`, rebinds to a different recipient `ou_rebound_new`, and removes route!
        async with admin_conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM dalton_channel_identities WHERE user_id = %s AND platform = 'feishu'",
                (pm_uid,),
            )
            await cur.execute(
                """
                INSERT INTO dalton_channel_identities (user_id, platform, platform_user_id)
                VALUES (%s, 'feishu', 'ou_rebound_new')
                """,
                (pm_uid,),
            )
            # Insert `sent` item 0 and item 1 for the NEW rebound recipient `ou_rebound_new` on `run_3rd`.
            # Reconciliation must NOT use today's `dalton_channel_identities` binding (`ou_rebound_new`)!
            k0_rebound = dtn_db.build_data_task_item_delivery_key(
                run_id=run_3rd,
                platform="feishu",
                recipient_id="ou_rebound_new",
                item_index=0,
            )
            k1_rebound = dtn_db.build_data_task_item_delivery_key(
                run_id=run_3rd,
                platform="feishu",
                recipient_id="ou_rebound_new",
                item_index=1,
            )
            await cur.execute(
                """
                INSERT INTO dalton_channel_deliveries (
                    delivery_key, kind, user_id, run_id, execution_id,
                    is_current, has_non_empty_text, platform, target_address,
                    status, total_chunks, sent_chunks, created_at, updated_at
                )
                VALUES
                (%s, 'data_task', %s, %s, %s::uuid, FALSE, TRUE, 'feishu', 'feishu:@me', 'sent', 1, 1, NOW(), NOW()),
                (%s, 'data_task', %s, %s, %s::uuid, FALSE, TRUE, 'feishu', 'feishu:@me', 'sent', 1, 1, NOW(), NOW())
                """,
                (k0_rebound, pm_uid, run_3rd, run_3rd, k1_rebound, pm_uid, run_3rd, run_3rd),
            )
            # Also seed an ambiguous legacy row (`run_ambiguous`, without `reconcile_recipient_id` in `payload_json`)
            # that has `sent` records for two conflicting recipients (`ou_r4_pm` and `ou_rebound_new`).
            legacy_ambig_payload = {
                "route_key": "data:tsmc-adr-premium",
                "automation_id": "data:tsmc-adr-premium",
                "job_key": "tsmc-adr-premium",
                "expected_item_count": 1,
                "feishu_cards": [{"card": {"schema": "2.0", "body": {"elements": [{"tag": "hr"}]}}}],
            }
            await cur.execute(
                """
                INSERT INTO dalton_notify_deliveries (
                    delivery_id, execution_id, automation_id, user_id, channel, target,
                    status, attempt_count, error_code, payload_json,
                    created_at, updated_at
                )
                VALUES (%s, %s, 'data:tsmc-adr-premium', %s, 'feishu', 'feishu:@me',
                        'pending', 3, 'delivery_uncertain', %s,
                        NOW() - INTERVAL '40 minutes', NOW() - INTERVAL '40 minutes')
                """,
                (str(uuid4()), run_ambiguous, pm_uid, Jsonb(legacy_ambig_payload)),
            )
            await cur.execute(
                """
                INSERT INTO dalton_channel_deliveries (
                    delivery_key, kind, user_id, run_id, execution_id,
                    is_current, has_non_empty_text, platform, target_address,
                    status, total_chunks, sent_chunks, created_at, updated_at
                )
                VALUES
                (%s, 'data_task', %s, %s, %s::uuid, FALSE, TRUE, 'feishu', 'feishu:@me', 'sent', 1, 1, NOW(), NOW()),
                (%s, 'data_task', %s, %s, %s::uuid, FALSE, TRUE, 'feishu', 'feishu:@me', 'sent', 1, 1, NOW(), NOW())
                """,
                (
                    dtn_db.build_data_task_item_delivery_key(
                        run_id=run_ambiguous, platform="feishu", recipient_id="ou_r4_pm", item_index=0
                    ),
                    pm_uid,
                    run_ambiguous,
                    run_ambiguous,
                    dtn_db.build_data_task_item_delivery_key(
                        run_id=run_ambiguous, platform="feishu", recipient_id="ou_rebound_new", item_index=0
                    ),
                    pm_uid,
                    run_ambiguous,
                    run_ambiguous,
                ),
            )

        # Remove route in preferences to confirm reconciliation matches original persisted target/items, not current routes!
        await upsert_user_preferences(
            user_id=pm_uid,
            model_preference={
                "dalton_notify_enabled": True,
                "dalton_notify_targets": ["feishu:user:ou_r4_pm"],
                "dalton_notify_routes": {"data:tsmc-adr-premium": []},
            },
            conn=admin_conn,
        )

        # Verify that neither the new rebound recipient's `sent` rows nor the ambiguous legacy row reconcile!
        assert await notify_dispatch_mod.retry_failed_notify_deliveries(
            limit=5,
            max_attempts=3,
            stale_pending_minutes=10,
            data_task_notify_fn=gw_spy,
        ) == 0
        async with admin_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT execution_id, status FROM dalton_notify_deliveries WHERE execution_id IN (%s, %s)",
                (run_3rd, run_ambiguous),
            )
            statuses_before = {r["execution_id"]: r["status"] for r in await cur.fetchall()}
            assert statuses_before == {run_3rd: "pending", run_ambiguous: "pending"}

        # Now also unlink the user completely (`DELETE FROM dalton_channel_identities`) before the original recipient's
        # delayed item 1 (`k1_3rd` for `ou_r4_pm`) completes -> reconciliation still succeeds using persisted recipient!
        async with admin_conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM dalton_channel_identities WHERE user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM dalton_notify_deliveries WHERE execution_id = %s",
                (run_ambiguous,),
            )
            await cur.execute(
                """
                INSERT INTO dalton_channel_deliveries (
                    delivery_key, kind, user_id, run_id, execution_id,
                    is_current, has_non_empty_text, platform, target_address,
                    status, total_chunks, sent_chunks, created_at, updated_at
                )
                VALUES (%s, 'data_task', %s, %s, %s::uuid, FALSE, TRUE, 'feishu', 'feishu:@me', 'sent', 1, 1, NOW(), NOW())
                """,
                (k1_3rd, pm_uid, run_3rd, run_3rd),
            )

        reconciled_sent = await notify_dispatch_mod.retry_failed_notify_deliveries(
            limit=5,
            max_attempts=3,
            stale_pending_minutes=10,
            data_task_notify_fn=gw_spy,
        )
        assert reconciled_sent == 1
        assert observed_send_run_ids == []
        assert claim_spy.call_count == 0

        async with admin_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT status, attempt_count, error_code FROM dalton_notify_deliveries WHERE execution_id = %s",
                (run_3rd,),
            )
            assert await cur.fetchone() == {
                "status": "sent",
                "attempt_count": 3,
                "error_code": None,
            }
            await cur.execute(
                "SELECT notify_status FROM dalton_data_task_runs WHERE run_id = %s::uuid",
                (run_3rd,),
            )
            assert (await cur.fetchone())["notify_status"] == "dispatched"
            # Restore original identity `ou_r4_pm` for subsequent steps
            await cur.execute(
                """
                INSERT INTO dalton_channel_identities (user_id, platform, platform_user_id)
                VALUES (%s, 'feishu', 'ou_r4_pm')
                """,
                (pm_uid,),
            )

        # Restore route for subsequent retry queue progress check
        await upsert_user_preferences(
            user_id=pm_uid,
            model_preference={
                "dalton_notify_enabled": True,
                "dalton_notify_targets": ["feishu:user:ou_r4_pm"],
                "dalton_notify_routes": {"data:tsmc-adr-premium": ["feishu:user:ou_r4_pm"]},
            },
            conn=admin_conn,
        )

        # ---------------------------------------------------------------------
        # 2. Repeated and concurrent reconciliation (`asyncio.gather`)
        # ---------------------------------------------------------------------
        k0_conc = dtn_db.build_data_task_item_delivery_key(
            run_id=run_conc,
            platform="feishu",
            recipient_id="ou_r4_pm",
            item_index=0,
        )
        async with admin_conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO dalton_notify_deliveries (
                    delivery_id, execution_id, automation_id, user_id, channel, target,
                    status, attempt_count, error_code, payload_json,
                    created_at, updated_at
                )
                VALUES (%s, %s, 'data:tsmc-adr-premium', %s, 'feishu', 'feishu:@me',
                        'pending', 3, 'in_flight', %s,
                        NOW() - INTERVAL '30 minutes', NOW() - INTERVAL '30 minutes')
                """,
                (
                    str(uuid4()),
                    run_conc,
                    pm_uid,
                    Jsonb({**one_card_payload, "reconcile_delivery_keys": [k0_conc]}),
                ),
            )
            await cur.execute(
                """
                INSERT INTO dalton_channel_deliveries (
                    delivery_key, kind, user_id, run_id, execution_id,
                    is_current, has_non_empty_text, platform, target_address,
                    status, total_chunks, sent_chunks, created_at, updated_at
                )
                VALUES (%s, 'data_task', %s, %s, %s::uuid, FALSE, TRUE, 'feishu', 'feishu:@me', 'sent', 1, 1, NOW(), NOW())
                """,
                (k0_conc, pm_uid, run_conc, run_conc),
            )

        conc_counts = await asyncio.gather(
            *(dtn_db.reconcile_uncertain_data_task_deliveries(limit=5) for _ in range(4))
        )
        assert sum(conc_counts) == 1
        assert await dtn_db.reconcile_uncertain_data_task_deliveries(limit=5) == 0

        # ---------------------------------------------------------------------
        # 3. Fairness: 6 older exhausted uncertain `data:` entries +
        #    newer retryable `data:` `failed` entry + ordinary non-`data:` `pending`/`failed` rows (`limit=5`)
        # ---------------------------------------------------------------------
        async with admin_conn.cursor() as cur:
            for idx, urid in enumerate(exhausted_uncertain_runs):
                ukey = dtn_db.build_data_task_item_delivery_key(
                    run_id=urid,
                    platform="feishu",
                    recipient_id="ou_r4_pm",
                    item_index=0,
                )
                age_mins = 120 - idx * 5
                await cur.execute(
                    """
                    INSERT INTO dalton_notify_deliveries (
                        delivery_id, execution_id, automation_id, user_id, channel, target,
                        status, attempt_count, error_code, payload_json,
                        created_at, updated_at
                    )
                    VALUES (%s, %s, 'data:tsmc-adr-premium', %s, 'feishu', 'feishu:@me',
                            'pending', 3, 'delivery_uncertain', %s,
                            NOW() - make_interval(mins => %s),
                            NOW() - make_interval(mins => %s))
                    """,
                    (
                        str(uuid4()),
                        urid,
                        pm_uid,
                        Jsonb({**one_card_payload, "reconcile_delivery_keys": [ukey]}),
                        age_mins,
                        age_mins,
                    ),
                )
                # Seed idx=0 as `in_flight` (so late durable `sent` via I-7 progress is permitted
                # under ALLOWED_DELIVERY_STATUS_TRANSITIONS) and idx>0 as terminal `unknown`.
                item_status = "in_flight" if idx == 0 else "unknown"
                await cur.execute(
                    """
                    INSERT INTO dalton_channel_deliveries (
                        delivery_key, kind, user_id, run_id, execution_id,
                        is_current, has_non_empty_text, platform, target_address,
                        status, total_chunks, sent_chunks, created_at, updated_at
                    )
                    VALUES (%s, 'data_task', %s, %s, %s::uuid, FALSE, TRUE, 'feishu', 'feishu:@me', %s, 1, 0, NOW(), NOW())
                    """,
                    (ukey, pm_uid, urid, urid, item_status),
                )

            # Newer retryable `data:` `failed` row (`attempt_count = 1`) placed AFTER all 6 old uncertain rows
            await cur.execute(
                """
                INSERT INTO dalton_notify_deliveries (
                    delivery_id, execution_id, automation_id, user_id, channel, target,
                    status, attempt_count, error_code, payload_json,
                    created_at, updated_at
                )
                VALUES (%s, %s, 'data:tsmc-adr-premium', %s, 'feishu', 'feishu:user:ou_r4_pm',
                        'failed', 1, 'http_502', %s, NOW(), NOW())
                """,
                (
                    str(uuid4()),
                    retry_run_id,
                    pm_uid,
                    Jsonb(
                        {
                            **one_card_payload,
                            "run_id": retry_run_id,
                            "text": "Retryable summary",
                        }
                    ),
                ),
            )
            # Seed ordinary non-`data:` rows AFTER the 6 exhausted uncertain `data:` rows:
            # (a) an ordinary `pending` row with `attempt_count = 3` and `error_code = 'delivery_uncertain'`
            #     (must NOT be excluded by `data:` uncertain rules; transitions to `failed`/`attempts_exhausted`);
            # (b) an ordinary `failed` row (`attempt_count = 1`, `channel = 'unknown_test_channel'`)
            #     (must be claimed and processed by `retry_failed_notify_deliveries` within `limit=5`!).
            await cur.execute(
                """
                INSERT INTO dalton_notify_deliveries (
                    delivery_id, execution_id, automation_id, user_id, channel, target,
                    status, attempt_count, error_code, payload_json,
                    created_at, updated_at
                )
                VALUES
                (%s, %s, 'briefing:morning', %s, 'feishu', 'feishu:oc_ord_1',
                 'pending', 3, 'delivery_uncertain', %s,
                 NOW() - INTERVAL '25 minutes', NOW() - INTERVAL '25 minutes'),
                (%s, %s, 'briefing:evening', %s, 'unknown_test_channel', 'unknown:target_1',
                 'failed', 1, 'http_502', %s, NOW(), NOW())
                """,
                (
                    str(uuid4()),
                    ordinary_exhausted_exec_id,
                    pm_uid,
                    Jsonb({"title": "Morning Briefing", "summary": "Ordinary non-data pending row"}),
                    str(uuid4()),
                    ordinary_retry_exec_id,
                    pm_uid,
                    Jsonb({"title": "Evening Briefing", "summary": "Ordinary non-data retryable row"}),
                ),
            )

        # Also verify `claim_target_delivery` still claims an ordinary non-`data:` row even if its `error_code` was `delivery_uncertain`
        ordinary_claim_ok = await notify_dispatch_mod.claim_target_delivery(
            execution_id=ordinary_retry_exec_id,
            automation_id="briefing:evening",
            user_id=pm_uid,
            channel="unknown_test_channel",
            target="unknown:target_claim_check",
            payload={"title": "Claim check"},
            stale_pending_minutes=10,
        )
        assert ordinary_claim_ok is True
        async with admin_conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM dalton_notify_deliveries WHERE execution_id = %s AND target = 'unknown:target_claim_check'",
                (ordinary_retry_exec_id,),
            )

        progressed = await notify_dispatch_mod.retry_failed_notify_deliveries(
            limit=5,
            max_attempts=3,
            stale_pending_minutes=10,
            data_task_notify_fn=gw_spy,
        )
        assert progressed == 1
        # Only the newer retryable `data:` `failed` row was sent via `data_task_notify_fn`;
        # zero send/claim calls for the 6 uncertain `data:` rows, and both ordinary non-`data:` rows were processed!
        assert observed_send_run_ids == [retry_run_id]
        assert claim_spy.call_count == 0

        async with admin_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT status, attempt_count, error_code FROM dalton_notify_deliveries WHERE execution_id = %s",
                (retry_run_id,),
            )
            assert await cur.fetchone() == {
                "status": "sent",
                "attempt_count": 2,
                "error_code": None,
            }
            await cur.execute(
                "SELECT status, attempt_count, error_code FROM dalton_notify_deliveries WHERE execution_id = %s",
                (ordinary_exhausted_exec_id,),
            )
            assert await cur.fetchone() == {
                "status": "failed",
                "attempt_count": 3,
                "error_code": "attempts_exhausted",
            }
            await cur.execute(
                "SELECT status, attempt_count, error_code FROM dalton_notify_deliveries WHERE execution_id = %s",
                (ordinary_retry_exec_id,),
            )
            assert await cur.fetchone() == {
                "status": "skipped",
                "attempt_count": 1,
                "error_code": "toggle_off",
            }
            await cur.execute(
                "SELECT COUNT(*) AS cnt FROM dalton_notify_deliveries WHERE execution_id = ANY(%s) AND status = 'pending'",
                (exhausted_uncertain_runs,),
            )
            assert (await cur.fetchone())["cnt"] == 6

        # Late durable `sent` arrives on `exhausted_uncertain_runs[0]` while 5 other uncertain rows remain unresolved (`limit=5`)
        late_key = dtn_db.build_data_task_item_delivery_key(
            run_id=exhausted_uncertain_runs[0],
            platform="feishu",
            recipient_id="ou_r4_pm",
            item_index=0,
        )
        await cg_db.update_delivery_progress(
            delivery_key=late_key,
            sent_chunks=1,
            total_chunks=1,
            platform_message_ids=["om_late_ack_0"],
            status="sent",
        )
        late_progressed = await notify_dispatch_mod.retry_failed_notify_deliveries(
            limit=5,
            max_attempts=3,
            stale_pending_minutes=10,
            data_task_notify_fn=gw_spy,
        )
        assert late_progressed == 1
        assert observed_send_run_ids == [retry_run_id]
        assert claim_spy.call_count == 0

        async with admin_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT status, attempt_count, error_code FROM dalton_notify_deliveries WHERE execution_id = %s",
                (exhausted_uncertain_runs[0],),
            )
            assert await cur.fetchone() == {
                "status": "sent",
                "attempt_count": 3,
                "error_code": None,
            }

        # ---------------------------------------------------------------------
        # 4. Simulated database read failure leaves remaining 5 uncertain rows intact
        # ---------------------------------------------------------------------
        @asynccontextmanager
        async def _failing_reconcile_conn(_c: Any = None):
            raise psycopg.OperationalError("simulated read error during reconciliation")
            yield  # pragma: no cover

        monkeypatch.setattr(
            dtn_db,
            "get_db_connection",
            create_autospec(connection_factory, side_effect=_failing_reconcile_conn),
        )
        assert await dtn_db.reconcile_uncertain_data_task_deliveries(limit=5) == 0

        async with admin_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM dalton_notify_deliveries
                WHERE execution_id = ANY(%s)
                  AND status = 'pending'
                  AND attempt_count = 3
                  AND error_code = 'delivery_uncertain'
                """,
                (exhausted_uncertain_runs[1:],),
            )
            assert (await cur.fetchone())["cnt"] == 5
    finally:
        async with admin_conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM dalton_notify_deliveries WHERE execution_id = ANY(%s)",
                (all_notify_exec_ids,),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_deliveries WHERE run_id = ANY(%s)",
                (all_run_ids,),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_identities WHERE user_id IN (%s, %s)",
                (pm_uid, other_uid),
            )
            await cur.execute(
                "DELETE FROM dalton_data_task_runs WHERE run_id = ANY(%s::uuid[])",
                (all_run_ids,),
            )
            await cur.execute(
                "DELETE FROM dalton_data_task_defs WHERE job_key = 'tsmc-adr-premium'"
            )
            await cur.execute(
                "DELETE FROM user_preferences WHERE user_id IN (%s, %s)",
                (pm_uid, other_uid),
            )
            await cur.execute(
                "DELETE FROM dalton_credential_holder WHERE holder_user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM users WHERE user_id IN (%s, %s)",
                (pm_uid, other_uid),
            )
        await admin_conn.close()


@pytest.mark.asyncio
async def test_persisted_image_metadata_finalization_and_tamper_rejection_db(
    migrated_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Persisted image metadata finalization and tamper rejection against real isolated PostgreSQL:
    - `finalize_task_run` commits `status='succeeded'`, `notify_status='pending_dispatch'`, and `outbox_payload`
      containing verified positive `size_bytes` and 64-hex `sha256` for representative T52 and T54 reports;
    - `/plan` and `/runs/{run_id}/artifacts/{artifact_id}` succeed when on-disk PNG matches persisted `size_bytes` and `sha256`;
    - Replacing the on-disk PNG with a different valid PNG of the exact same byte length causes both a fresh `/plan`
      request (rebuilt from persisted DB state) and `/runs/{run_id}/artifacts/{artifact_id}` to reject it (`artifact_sha256_mismatch`);
    - Unsuccessful image preparation (mismatched supplied digest or missing image) commits `status='failed'`,
      `notify_status='skipped'`, `outbox_payload=NULL`, and cannot authorize or claim a delivery (`run_not_succeeded`);
    - Historical image record in DB without `size_bytes`/`sha256` is rejected (`artifact_metadata_missing`) without
      recomputing digests from disk or mutating DB state, while text-only runs continue to work.
    """
    from src.dalton.data_jobs import scheduler as sched
    from src.dalton.data_jobs.container_runner import ContainerInspectionOutcome
    from src.dalton.data_jobs.evaluators import TaskEvaluationResult

    dsn = migrated_dsn
    pm_uid = f"pm-img-meta-{uuid4().hex[:8]}"
    run_t52 = str(uuid4())
    run_t54 = str(uuid4())
    run_prep_fail = str(uuid4())
    run_legacy_unprepared = str(uuid4())
    run_text_only = str(uuid4())
    all_runs = [run_t52, run_t54, run_prep_fail, run_legacy_unprepared, run_text_only]

    path_map = build_path_map(
        host_var_dir=tmp_path / "img_h_var",
        backend_var_dir=tmp_path / "img_b_var",
    )

    @asynccontextmanager
    async def _real_db_conn(conn: Any = None):
        if conn is not None:
            yield conn
            return
        c = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
        try:
            yield c
        finally:
            await c.close()

    async def _real_get_prefs(user_id: str) -> dict[str, Any] | None:
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as c:
            async with c.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT model_preference, other_preference FROM user_preferences WHERE user_id = %s",
                    (user_id,),
                )
                return await cur.fetchone()

    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setattr(
        dtn_db,
        "build_path_map",
        create_autospec(dtn_db.build_path_map, return_value=path_map),
    )
    monkeypatch.setattr(
        roles_mod,
        "get_db_connection",
        create_autospec(roles_mod.get_db_connection, side_effect=_real_db_conn),
    )
    monkeypatch.setattr(
        dtn_db,
        "get_db_connection",
        create_autospec(dtn_db.get_db_connection, side_effect=_real_db_conn),
    )
    monkeypatch.setattr(
        cg_db,
        "get_db_connection",
        create_autospec(cg_db.get_db_connection, side_effect=_real_db_conn),
    )
    monkeypatch.setattr(
        model_prefs_mod,
        "get_user_preferences",
        create_autospec(model_prefs_mod.get_user_preferences, side_effect=_real_get_prefs),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "get_user_tier",
        create_autospec(access_tiers_mod.get_user_tier, return_value="admin"),
    )
    monkeypatch.setattr(
        sched,
        "check_scheduler_lock",
        create_autospec(sched.check_scheduler_lock, return_value=None),
    )
    monkeypatch.setattr(
        sched,
        "freeze_task_run_artifacts",
        create_autospec(sched.freeze_task_run_artifacts, return_value=None),
    )
    monkeypatch.setattr(
        sched,
        "cleanup_run_secrets_dir",
        create_autospec(sched.cleanup_run_secrets_dir, return_value=None),
    )

    png_orig = _make_valid_png_bytes(width=16, height=16, rgb=(20, 90, 180))
    png_same_len_tampered = _make_valid_png_bytes(width=16, height=16, rgb=(210, 40, 60))
    png_diff_len = _make_valid_png_bytes(width=28, height=20, rgb=(40, 160, 80))
    assert len(png_orig) == len(png_same_len_tampered)
    assert len(png_orig) != len(png_diff_len)
    assert hashlib.sha256(png_orig).hexdigest() != hashlib.sha256(png_same_len_tampered).hexdigest()

    admin_conn = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
    try:
        manifest = load_data_task_manifest()
        slot_base = datetime(2026, 11, 10, 8, 0, tzinfo=timezone.utc)
        async with admin_conn.transaction():
            await sync_manifest_to_db(admin_conn, manifest)
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_data_task_defs
                    SET enabled = TRUE, notify_enabled = TRUE
                    WHERE job_key IN ('softbank-nav-monitor', 'tsmc-adr-premium')
                    """
                )
                await cur.execute(
                    """
                    INSERT INTO users (user_id, email, name, created_at, updated_at)
                    VALUES (%s, %s, %s, NOW(), NOW())
                    ON CONFLICT (user_id) DO NOTHING
                    """,
                    (pm_uid, f"{pm_uid}@synth.local", pm_uid),
                )
                await _seed_admin_role(cur, pm_uid)
                await cur.execute(
                    """
                    INSERT INTO dalton_channel_identities (user_id, platform, platform_user_id)
                    VALUES (%s, 'feishu', 'ou_img_meta_pm')
                    """,
                    (pm_uid,),
                )
                # Insert `running` rows for `run_t52`, `run_t54`, and `run_prep_fail` to finalize via `finalize_task_run`
                for idx, (rid, jkey) in enumerate(
                    [
                        (run_t52, "softbank-nav-monitor"),
                        (run_t54, "tsmc-adr-premium"),
                        (run_prep_fail, "softbank-nav-monitor"),
                    ]
                ):
                    s_utc = slot_base + timedelta(minutes=idx * 5)
                    await cur.execute(
                        """
                        INSERT INTO dalton_data_task_runs (
                            run_id, job_key, trigger_source, scheduled_slot_utc,
                            deadline_utc, status, notify_status
                        )
                        VALUES (%s::uuid, %s, 'cron', %s, %s, 'running', 'skipped')
                        """,
                        (rid, jkey, s_utc, s_utc + timedelta(minutes=10)),
                    )
                # Insert historical image record without `size_bytes`/`sha256` and a text-only record
                legacy_unprepared_outbox = {
                    "text": "Legacy unprepared image report",
                    "feishu_cards": [
                        {
                            "card": {"schema": "2.0", "body": {"elements": [{"tag": "__img__", "path": "ph_leg"}]}},
                            "images": [{"placeholder": "ph_leg", "path": "images/c0.png"}],
                        }
                    ],
                }
                text_only_outbox = {
                    "text": "Text-only report summary",
                    "feishu_cards": [
                        {
                            "card": {
                                "schema": "2.0",
                                "body": {"elements": [{"tag": "markdown", "content": "Text only"}]},
                            },
                            "images": [],
                        }
                    ],
                }
                await cur.execute(
                    """
                    INSERT INTO dalton_data_task_runs (
                        run_id, job_key, trigger_source, scheduled_slot_utc,
                        deadline_utc, status, notify_status, outbox_payload, notify_preview, completed_at
                    )
                    VALUES
                    (%s::uuid, 'softbank-nav-monitor', 'cron', %s, %s, 'succeeded', 'pending_dispatch', %s, %s, NOW()),
                    (%s::uuid, 'tsmc-adr-premium', 'cron', %s, %s, 'succeeded', 'pending_dispatch', %s, %s, NOW())
                    """,
                    (
                        run_legacy_unprepared,
                        slot_base + timedelta(minutes=30),
                        slot_base + timedelta(minutes=40),
                        Jsonb(legacy_unprepared_outbox),
                        Jsonb(legacy_unprepared_outbox),
                        run_text_only,
                        slot_base + timedelta(minutes=45),
                        slot_base + timedelta(minutes=55),
                        Jsonb(text_only_outbox),
                        Jsonb(text_only_outbox),
                    ),
                )
            await upsert_user_preferences(
                user_id=pm_uid,
                model_preference={
                    "dalton_notify_enabled": True,
                    "dalton_notify_targets": ["feishu:user:ou_img_meta_pm"],
                    "dalton_notify_routes": {
                        "data:softbank-nav-monitor": ["feishu:user:ou_img_meta_pm"],
                        "data:tsmc-adr-premium": ["feishu:user:ou_img_meta_pm"],
                    },
                },
                conn=admin_conn,
            )

        # Stage artifacts on disk for `run_t52`, `run_t54`, `run_prep_fail`, and `run_legacy_unprepared`
        for rid in (run_t52, run_t54, run_prep_fail, run_legacy_unprepared):
            rdir = path_map.backend_run_artifacts_dir(rid)
            (rdir / "images").mkdir(parents=True, exist_ok=True)
            (rdir / "images" / "c0.png").write_bytes(png_orig)

        # 1. Finalize `run_t52` and `run_t54` via `finalize_task_run` against real PostgreSQL
        for idx, (rid, jkey, label) in enumerate(
            [
                (run_t52, "softbank-nav-monitor", "T52 Pre-Market"),
                (run_t54, "tsmc-adr-premium", "T54 Post-Market"),
            ]
        ):
            rdir = path_map.backend_run_artifacts_dir(rid)
            raw_ob = {
                "text": f"{label} summary",
                "feishu_cards": [
                    {
                        "card": {
                            "schema": "2.0",
                            "header": {"title": {"tag": "plain_text", "content": label}},
                            "body": {"elements": [{"tag": "__img__", "path": "ph_0"}]},
                        },
                        "images": [{"placeholder": "ph_0", "path": "images/c0.png"}],
                    }
                ],
            }
            (rdir / "outbox.json").write_text(json.dumps(raw_ob), encoding="utf-8")
            slot_val = slot_base + timedelta(minutes=idx * 5)
            claimed = sched.ClaimedTaskRun(
                run_id=rid,
                job_key=jkey,
                generation=1,
                runner="container",
                command_argv=["python", "-m", "task"],
                workdir="/workspace",
                timeout_seconds=120,
                no_output_timeout_seconds=60,
                required_secrets=[],
                notify_enabled=True,
                scheduled_slot_utc=slot_val,
                deadline_utc=slot_val + timedelta(minutes=10),
                trigger_source="cron",
                is_trial=False,
            )
            ok_fin, _ = await sched.finalize_task_run(
                admin_conn,
                lock_conn=object(),
                docker_client=None,
                claimed=claimed,
                container_id=None,
                outcome=ContainerInspectionOutcome(
                    container_id="cid-fin",
                    running=False,
                    exit_code=0,
                    oom_killed=False,
                    log_tail="ok",
                ),
                evaluation=TaskEvaluationResult(ok=True, status="succeeded"),
                outbox_payload=raw_ob,
                frozen_manifest={"job_key": jkey, "status": "ok"},
                path_map=path_map,
            )
            assert ok_fin is True

            async with admin_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT status, notify_status, outbox_payload FROM dalton_data_task_runs WHERE run_id = %s::uuid",
                    (rid,),
                )
                row_db = await cur.fetchone()
                assert row_db["status"] == "succeeded"
                assert row_db["notify_status"] == "pending_dispatch"
                img_db = row_db["outbox_payload"]["feishu_cards"][0]["images"][0]
                assert img_db["size_bytes"] == len(png_orig)
                assert img_db["sha256"] == hashlib.sha256(png_orig).hexdigest()

        # 2. Finalize `run_prep_fail` with mismatched supplied sha256 -> commits `failed`, `skipped`, `outbox_payload=NULL`
        bad_ob = {
            "text": "Bad digest",
            "feishu_cards": [
                {
                    "card": {"schema": "2.0", "body": {"elements": [{"tag": "__img__", "path": "ph_0"}]}},
                    "images": [
                        {
                            "placeholder": "ph_0",
                            "path": "images/c0.png",
                            "size_bytes": len(png_orig),
                            "sha256": "0" * 64,
                        }
                    ],
                }
            ],
        }
        fail_slot = slot_base + timedelta(minutes=10)
        claimed_fail = sched.ClaimedTaskRun(
            run_id=run_prep_fail,
            job_key="softbank-nav-monitor",
            generation=1,
            runner="container",
            command_argv=["python", "-m", "task"],
            workdir="/workspace",
            timeout_seconds=120,
            no_output_timeout_seconds=60,
            required_secrets=[],
            notify_enabled=True,
            scheduled_slot_utc=fail_slot,
            deadline_utc=fail_slot + timedelta(minutes=10),
            trigger_source="cron",
            is_trial=False,
        )
        ok_fail_fin, _ = await sched.finalize_task_run(
            admin_conn,
            lock_conn=object(),
            docker_client=None,
            claimed=claimed_fail,
            container_id=None,
            outcome=ContainerInspectionOutcome(
                container_id="cid-fail",
                running=False,
                exit_code=0,
                oom_killed=False,
                log_tail="ok",
            ),
            evaluation=TaskEvaluationResult(ok=True, status="succeeded"),
            outbox_payload=bad_ob,
            frozen_manifest={"job_key": "softbank-nav-monitor", "status": "ok"},
            path_map=path_map,
        )
        assert ok_fail_fin is True
        async with admin_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT status, notify_status, outbox_payload, failure_reason FROM dalton_data_task_runs WHERE run_id = %s::uuid",
                (run_prep_fail,),
            )
            fail_row = await cur.fetchone()
            assert fail_row["status"] == "failed"
            assert fail_row["notify_status"] == "skipped"
            assert fail_row["outbox_payload"] is None
            assert "report_preparation_failed" in str(fail_row["failure_reason"])

        # 3. Exercise internal FastAPI `/plan` and `/runs/{run_id}/artifacts/{artifact_id}` endpoints against real PostgreSQL
        app = FastAPI()
        app.include_router(dalton_router)
        headers = {"X-Service-Token": SERVICE_TOKEN}
        plan_ep = "/api/v1/dalton/channels/internal/data-task-notifications/plan"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://backend.test",
        ) as client:
            # (a) Valid prepared run (`run_t52`): `/plan` and `/runs/{run_id}/artifacts/{artifact_id}` succeed
            plan_res = await client.post(
                plan_ep,
                headers=headers,
                json={"run_id": run_t52, "target": "feishu:@me"},
            )
            assert plan_res.status_code == 200
            plan_body = plan_res.json()
            assert plan_body["authorized"] is True, plan_body
            artifact_id = plan_body["items"][0]["images"][0]["artifact_id"]
            assert artifact_id == "card0-img0"

            art_res = await client.get(
                f"/api/v1/dalton/channels/internal/data-task-notifications/runs/{run_t52}/artifacts/{artifact_id}",
                headers=headers,
            )
            assert art_res.status_code == 200
            assert art_res.content == png_orig
            assert art_res.headers["x-artifact-sha256"] == hashlib.sha256(png_orig).hexdigest()

            # (b) Replace on-disk PNG for `run_t52` with a different valid PNG of the EXACT SAME byte length:
            #     both a fresh `/plan` call (rebuilt from persisted DB state) and `/runs/{run_id}/artifacts/{artifact_id}` reject it!
            t52_img_path = path_map.backend_run_artifacts_dir(run_t52) / "images" / "c0.png"
            t52_img_path.write_bytes(png_same_len_tampered)

            tampered_plan_res = await client.post(
                plan_ep,
                headers=headers,
                json={"run_id": run_t52, "target": "feishu:@me"},
            )
            assert tampered_plan_res.status_code == 200
            assert tampered_plan_res.json()["authorized"] is False
            assert tampered_plan_res.json()["code"] == "artifact_sha256_mismatch"

            tampered_art_res = await client.get(
                f"/api/v1/dalton/channels/internal/data-task-notifications/runs/{run_t52}/artifacts/{artifact_id}",
                headers=headers,
            )
            assert tampered_art_res.status_code == 422
            assert tampered_art_res.json()["detail"]["code"] == "artifact_sha256_mismatch"

            # Different-byte-length valid PNG replacement is rejected with `artifact_size_mismatch`
            t52_img_path.write_bytes(png_diff_len)
            diff_len_plan_res = await client.post(
                plan_ep,
                headers=headers,
                json={"run_id": run_t52, "target": "feishu:@me"},
            )
            assert diff_len_plan_res.status_code == 200
            assert diff_len_plan_res.json()["authorized"] is False
            assert diff_len_plan_res.json()["code"] == "artifact_size_mismatch"

            # (c) Unsuccessful preparation run (`run_prep_fail`) cannot authorize or claim a delivery (`run_not_succeeded`)
            prep_fail_plan_res = await client.post(
                plan_ep,
                headers=headers,
                json={"run_id": run_prep_fail, "target": "feishu:@me"},
            )
            assert prep_fail_plan_res.status_code == 200
            assert prep_fail_plan_res.json()["authorized"] is False
            assert prep_fail_plan_res.json()["code"] == "run_not_succeeded"

            # (d) Historical image record without `size_bytes`/`sha256` (`run_legacy_unprepared`) is rejected
            #     with `artifact_metadata_missing` without recomputing digests from disk
            legacy_plan_res = await client.post(
                plan_ep,
                headers=headers,
                json={"run_id": run_legacy_unprepared, "target": "feishu:@me"},
            )
            assert legacy_plan_res.status_code == 200
            assert legacy_plan_res.json()["authorized"] is False
            assert legacy_plan_res.json()["code"] == "artifact_metadata_missing"

            # (e) Text-only run (`run_text_only`) continues to authorize and build plans normally
            text_plan_res = await client.post(
                plan_ep,
                headers=headers,
                json={"run_id": run_text_only, "target": "feishu:@me"},
            )
            assert text_plan_res.status_code == 200
            assert text_plan_res.json()["authorized"] is True
            assert len(text_plan_res.json()["items"]) == 1
    finally:
        async with admin_conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM dalton_notify_deliveries WHERE execution_id = ANY(%s)",
                (all_runs,),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_deliveries WHERE run_id = ANY(%s)",
                (all_runs,),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_identities WHERE user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM dalton_data_task_runs WHERE run_id = ANY(%s::uuid[])",
                (all_runs,),
            )
            await cur.execute(
                "DELETE FROM dalton_data_task_defs WHERE job_key IN ('softbank-nav-monitor', 'tsmc-adr-premium')"
            )
            await cur.execute(
                "DELETE FROM user_preferences WHERE user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM dalton_credential_holder WHERE holder_user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM users WHERE user_id = %s",
                (pm_uid,),
            )
        await admin_conn.close()




@pytest.mark.asyncio
async def test_outer_delivery_identity_freeze_conflict_rejection_and_late_reconciliation_db(
    migrated_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enforce one persisted outer notification identity across plan, I-6 claim, scheduler, and late reconciliation:
    - Initial recipient A is frozen on `dalton_notify_deliveries` (`reconcile_platform`, `reconcile_recipient_id`,
      `reconcile_canonical_target`, `expected_item_count`, `reconcile_delivery_keys`);
    - Identical A retries on `/plan` and `/authorize-and-claim` succeed and preserve the frozen metadata;
    - Rebinding `dalton_channel_identities` to B causes `/plan` (`authorized: False, code: 'recipient_identity_conflict'`),
      `/authorize-and-claim` (`claim_status: 'denied', code: 'recipient_identity_conflict'`), and scheduler dispatch
      to reject B with zero B rows in `dalton_channel_deliveries` and unchanged outer A metadata SHA-256;
    - Concurrent first-time `/plan` and `/authorize-and-claim` calls serialize deterministically and seed a single
      frozen outer identity that `claim_target_delivery` transitions to `attempt_count = 1`;
    - Partial/malformed stored outer metadata (`invalid_reconcile_metadata`) and disagreeing candidate alias rows
      (`feishu:@me` vs `feishu:user:...`) are rejected without stamping a subset;
    - After unlinking A (`DELETE FROM dalton_channel_identities`), new `/plan` and `/authorize-and-claim` calls are
      denied (`not_linked`), while late completion of A's item in `dalton_channel_deliveries` reconciles the outer
      delivery to `sent` and the run to `dispatched` with zero send or claim calls.
    """
    dsn = migrated_dsn
    pm_uid = f"pm-freeze-{uuid4().hex[:8]}"
    identity_a = f"ou_identity_a_{uuid4().hex[:6]}"
    identity_b = f"ou_identity_b_{uuid4().hex[:6]}"
    run_main = str(uuid4())
    run_conc_first = str(uuid4())
    run_malformed = str(uuid4())
    run_disagree = str(uuid4())
    all_runs = [run_main, run_conc_first, run_malformed, run_disagree]

    path_map = build_path_map(
        host_var_dir=tmp_path / "freeze_h_var",
        backend_var_dir=tmp_path / "freeze_b_var",
    )
    outbox = {
        "text": "Identity freeze report",
        "feishu_cards": [
            {
                "card": {
                    "schema": "2.0",
                    "header": {"title": {"tag": "plain_text", "content": "Identity Freeze"}},
                    "body": {"elements": [{"tag": "markdown", "content": "Card 0"}]},
                },
                "images": [],
            }
        ],
    }
    for rid in all_runs:
        rdir = path_map.backend_run_artifacts_dir(rid)
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "outbox.json").write_text(json.dumps(outbox), encoding="utf-8")

    @asynccontextmanager
    async def _real_db_conn(conn: Any = None):
        if conn is not None:
            yield conn
            return
        c = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
        try:
            yield c
        finally:
            await c.close()

    async def _real_get_prefs(user_id: str) -> dict[str, Any] | None:
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as c:
            async with c.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT model_preference, other_preference FROM user_preferences WHERE user_id = %s",
                    (user_id,),
                )
                return await cur.fetchone()

    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    for mod in (dtn_db, cg_db, notify_dispatch_mod, roles_mod):
        monkeypatch.setattr(
            mod,
            "get_db_connection",
            create_autospec(mod.get_db_connection, side_effect=_real_db_conn),
        )
    monkeypatch.setattr(
        dtn_db,
        "build_path_map",
        create_autospec(dtn_db.build_path_map, return_value=path_map),
    )
    monkeypatch.setattr(
        model_prefs_mod,
        "get_user_preferences",
        create_autospec(model_prefs_mod.get_user_preferences, side_effect=_real_get_prefs),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "get_user_tier",
        create_autospec(access_tiers_mod.get_user_tier, return_value="admin"),
    )

    admin_conn = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
    try:
        manifest = load_data_task_manifest()
        slot_base = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
        async with admin_conn.transaction():
            await sync_manifest_to_db(admin_conn, manifest)
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_data_task_defs
                    SET enabled = TRUE, notify_enabled = TRUE
                    WHERE job_key = 'softbank-nav-monitor'
                    """
                )
                await cur.execute(
                    """
                    INSERT INTO users (user_id, email, name, created_at, updated_at)
                    VALUES (%s, %s, %s, NOW(), NOW())
                    ON CONFLICT (user_id) DO NOTHING
                    """,
                    (pm_uid, f"{pm_uid}@synth.local", pm_uid),
                )
                await _seed_admin_role(cur, pm_uid)
                await cur.execute(
                    """
                    INSERT INTO dalton_channel_identities (user_id, platform, platform_user_id)
                    VALUES (%s, 'feishu', %s)
                    """,
                    (pm_uid, identity_a),
                )
                for idx, rid in enumerate(all_runs):
                    s_utc = slot_base + timedelta(minutes=idx * 5)
                    await cur.execute(
                        """
                        INSERT INTO dalton_data_task_runs (
                            run_id, job_key, trigger_source, scheduled_slot_utc,
                            deadline_utc, status, notify_status, outbox_payload, notify_preview, completed_at
                        )
                        VALUES (%s::uuid, 'softbank-nav-monitor', 'cron', %s, %s, 'succeeded', 'pending_dispatch', %s, %s, NOW())
                        """,
                        (
                            rid,
                            s_utc,
                            s_utc + timedelta(minutes=10),
                            Jsonb(outbox),
                            Jsonb(outbox),
                        ),
                    )
                await cur.execute(
                    """
                    INSERT INTO dalton_notify_deliveries (
                        delivery_id, execution_id, automation_id, user_id, channel, target,
                        status, attempt_count, payload_json
                    )
                    VALUES (%s, %s, 'data:softbank-nav-monitor', %s, 'feishu', %s, 'pending', 1, %s)
                    """,
                    (
                        str(uuid4()),
                        run_main,
                        pm_uid,
                        f"feishu:user:{identity_a}",
                        Jsonb(
                            {
                                "route_key": "data:softbank-nav-monitor",
                                "automation_id": "data:softbank-nav-monitor",
                                "job_key": "softbank-nav-monitor",
                                "expected_item_count": 1,
                                **outbox,
                            }
                        ),
                    ),
                )
            await upsert_user_preferences(
                user_id=pm_uid,
                model_preference={
                    "dalton_notify_enabled": True,
                    "dalton_notify_targets": [f"feishu:user:{identity_a}"],
                    "dalton_notify_routes": {
                        "data:softbank-nav-monitor": [f"feishu:user:{identity_a}"]
                    },
                },
                conn=admin_conn,
            )

        app = FastAPI()
        app.include_router(dalton_router)
        headers = {"X-Service-Token": SERVICE_TOKEN}
        plan_ep = "/api/v1/dalton/channels/internal/data-task-notifications/plan"
        claim_ep = "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim"
        prog_ep = "/api/v1/dalton/channels/internal/deliveries/progress"

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://backend.test",
        ) as client:
            # 1. Initial recipient A plan and I-6 claim freeze A on `dalton_notify_deliveries`
            r_plan_a = await client.post(
                plan_ep,
                headers=headers,
                json={"run_id": run_main, "target": f"feishu:user:{identity_a}"},
            )
            assert r_plan_a.status_code == 200
            plan_a = r_plan_a.json()
            assert plan_a["authorized"] is True
            assert plan_a["recipient_id"] == identity_a
            key_a = plan_a["items"][0]["delivery_key"]
            assert key_a == dtn_db.build_data_task_item_delivery_key(
                run_id=run_main,
                platform="feishu",
                recipient_id=identity_a,
                item_index=0,
            )

            r_claim_a = await client.post(
                claim_ep,
                headers=headers,
                json={
                    "delivery_key": key_a,
                    "kind": "data_task",
                    "run_id": run_main,
                    "target": f"feishu:user:{identity_a}",
                    "platform": "feishu",
                    "has_non_empty_text": True,
                    "total_chunks": 1,
                },
            )
            assert r_claim_a.status_code == 200
            assert r_claim_a.json()["claim_status"] == "claimed"
            assert r_claim_a.json()["recipient_id"] == identity_a

            async with admin_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT payload_json FROM dalton_notify_deliveries WHERE execution_id = %s",
                    (run_main,),
                )
                outer_a_row = await cur.fetchone()
            assert outer_a_row is not None
            outer_a_payload = outer_a_row["payload_json"]
            assert outer_a_payload["reconcile_platform"] == "feishu"
            assert outer_a_payload["reconcile_recipient_id"] == identity_a
            assert outer_a_payload["reconcile_canonical_target"] == "feishu:@me"
            assert outer_a_payload["expected_item_count"] == 1
            assert outer_a_payload["reconcile_delivery_keys"] == [key_a]
            outer_a_sha = hashlib.sha256(
                json.dumps(outer_a_payload, sort_keys=True).encode("utf-8")
            ).hexdigest()

            # 2. Mark `key_a` as `failed` (`upload_failed`) and verify identical A retry succeeds on both `/plan` and `/authorize-and-claim`
            await client.post(
                prog_ep,
                headers=headers,
                json={
                    "delivery_key": key_a,
                    "sent_chunks": 0,
                    "total_chunks": 1,
                    "status": "failed",
                    "error_code": "upload_failed",
                },
            )
            r_plan_a_retry = await client.post(
                plan_ep,
                headers=headers,
                json={"run_id": run_main, "target": f"feishu:user:{identity_a}"},
            )
            assert r_plan_a_retry.json()["authorized"] is True
            assert r_plan_a_retry.json()["recipient_id"] == identity_a

            r_claim_a_retry = await client.post(
                claim_ep,
                headers=headers,
                json={
                    "delivery_key": key_a,
                    "kind": "data_task",
                    "run_id": run_main,
                    "target": f"feishu:user:{identity_a}",
                    "platform": "feishu",
                    "has_non_empty_text": True,
                    "total_chunks": 1,
                },
            )
            assert r_claim_a_retry.json()["claim_status"] == "claimed"

            # 3. Concurrent first-time `/plan` and `/authorize-and-claim` on `run_conc_first` (no pre-seeded outer row)
            key_conc_a = dtn_db.build_data_task_item_delivery_key(
                run_id=run_conc_first,
                platform="feishu",
                recipient_id=identity_a,
                item_index=0,
            )
            conc_results = await asyncio.gather(
                client.post(
                    plan_ep,
                    headers=headers,
                    json={"run_id": run_conc_first, "target": f"feishu:user:{identity_a}"},
                ),
                client.post(
                    plan_ep,
                    headers=headers,
                    json={"run_id": run_conc_first, "target": f"feishu:user:{identity_a}"},
                ),
                client.post(
                    claim_ep,
                    headers=headers,
                    json={
                        "delivery_key": key_conc_a,
                        "kind": "data_task",
                        "run_id": run_conc_first,
                        "target": f"feishu:user:{identity_a}",
                        "platform": "feishu",
                        "has_non_empty_text": True,
                        "total_chunks": 1,
                    },
                ),
                client.post(
                    claim_ep,
                    headers=headers,
                    json={
                        "delivery_key": key_conc_a,
                        "kind": "data_task",
                        "run_id": run_conc_first,
                        "target": f"feishu:user:{identity_a}",
                        "platform": "feishu",
                        "has_non_empty_text": True,
                        "total_chunks": 1,
                    },
                ),
            )
            assert conc_results[0].json()["authorized"] is True
            assert conc_results[1].json()["authorized"] is True
            assert sorted([conc_results[2].json()["claim_status"], conc_results[3].json()["claim_status"]]) == [
                "claimed",
                "in_flight_or_unknown",
            ]
            # Verify `claim_target_delivery` can claim the pre-seeded `attempt_count = 0` outer row and advance to `attempt_count = 1`
            claimed_seeded = await notify_dispatch_mod.claim_target_delivery(
                run_conc_first,
                "feishu",
                f"feishu:user:{identity_a}",
                user_id=pm_uid,
                automation_id="data:softbank-nav-monitor",
                payload={"route_key": "data:softbank-nav-monitor", **outbox},
            )
            assert claimed_seeded is True
            async with admin_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT attempt_count, payload_json FROM dalton_notify_deliveries WHERE execution_id = %s",
                    (run_conc_first,),
                )
                seeded_row = await cur.fetchone()
            assert seeded_row["attempt_count"] == 1
            assert seeded_row["payload_json"]["reconcile_recipient_id"] == identity_a
            assert seeded_row["payload_json"]["reconcile_delivery_keys"] == [key_conc_a]

            # 4. Rebind `dalton_channel_identities` to `identity_b`:
            #    both `/plan` and `/authorize-and-claim` for `run_main` must deny B (`recipient_identity_conflict`),
            #    insert zero B rows into `dalton_channel_deliveries`, and leave outer A metadata untouched!
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_channel_identities
                    SET platform_user_id = %s, updated_at = NOW()
                    WHERE user_id = %s AND platform = 'feishu'
                    """,
                    (identity_b, pm_uid),
                )

            r_plan_b = await client.post(
                plan_ep,
                headers=headers,
                json={"run_id": run_main, "target": f"feishu:user:{identity_a}"},
            )
            assert r_plan_b.status_code == 200
            plan_b = r_plan_b.json()
            assert plan_b["authorized"] is False
            assert plan_b["code"] == "recipient_identity_conflict"

            key_b = dtn_db.build_data_task_item_delivery_key(
                run_id=run_main,
                platform="feishu",
                recipient_id=identity_b,
                item_index=0,
            )
            r_claim_b = await client.post(
                claim_ep,
                headers=headers,
                json={
                    "delivery_key": key_b,
                    "kind": "data_task",
                    "run_id": run_main,
                    "target": f"feishu:user:{identity_a}",
                    "platform": "feishu",
                    "has_non_empty_text": True,
                    "total_chunks": 1,
                },
            )
            assert r_claim_b.status_code == 200
            claim_b = r_claim_b.json()
            assert claim_b["claim_status"] == "denied"
            assert claim_b["code"] == "recipient_identity_conflict"

            async with admin_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT COUNT(*) AS cnt FROM dalton_channel_deliveries WHERE delivery_key = %s",
                    (key_b,),
                )
                assert (await cur.fetchone())["cnt"] == 0

                await cur.execute(
                    "SELECT payload_json FROM dalton_notify_deliveries WHERE execution_id = %s",
                    (run_main,),
                )
                outer_after_b = (await cur.fetchone())["payload_json"]
            outer_after_b_sha = hashlib.sha256(
                json.dumps(outer_after_b, sort_keys=True).encode("utf-8")
            ).hexdigest()
            assert outer_after_b_sha == outer_a_sha
            assert outer_after_b["reconcile_recipient_id"] == identity_a
            assert outer_after_b["reconcile_delivery_keys"] == [key_a]

            # 5. Partial/malformed stored metadata (`run_malformed`) and disagreeing candidate alias rows (`run_disagree`)
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO dalton_notify_deliveries (
                        delivery_id, execution_id, automation_id, user_id, channel, target,
                        status, attempt_count, payload_json
                    )
                    VALUES
                    (%s, %s, 'data:softbank-nav-monitor', %s, 'feishu', %s, 'pending', 1, %s),
                    (%s, %s, 'data:softbank-nav-monitor', %s, 'feishu', 'feishu:@me', 'pending', 1, %s),
                    (%s, %s, 'data:softbank-nav-monitor', %s, 'feishu', %s, 'pending', 1, %s)
                    """,
                    (
                        str(uuid4()),
                        run_malformed,
                        pm_uid,
                        f"feishu:user:{identity_a}",
                        Jsonb({"route_key": "data:softbank-nav-monitor", "reconcile_recipient_id": identity_b}),
                        str(uuid4()),
                        run_disagree,
                        pm_uid,
                        Jsonb({"route_key": "data:softbank-nav-monitor"}),
                        str(uuid4()),
                        run_disagree,
                        pm_uid,
                        f"feishu:user:{identity_a}",
                        Jsonb(
                            {
                                "route_key": "data:softbank-nav-monitor",
                                **dtn_db.build_reconcile_identity_metadata(
                                    platform="feishu",
                                    recipient_id=identity_a,
                                    canonical_target_address="feishu:@me",
                                    delivery_keys=[
                                        dtn_db.build_data_task_item_delivery_key(
                                            run_id=run_disagree,
                                            platform="feishu",
                                            recipient_id=identity_a,
                                            item_index=0,
                                        )
                                    ],
                                ),
                            }
                        ),
                    ),
                )

            r_malformed = await client.post(
                plan_ep,
                headers=headers,
                json={"run_id": run_malformed, "target": f"feishu:user:{identity_a}"},
            )
            assert r_malformed.json()["authorized"] is False
            assert r_malformed.json()["code"] == "invalid_reconcile_metadata"

            r_disagree = await client.post(
                plan_ep,
                headers=headers,
                json={"run_id": run_disagree, "target": f"feishu:user:{identity_a}"},
            )
            assert r_disagree.json()["authorized"] is False
            assert r_disagree.json()["code"] == "recipient_identity_conflict"
            # Verify the unstamped candidate row on `run_disagree` (`feishu:@me`) was NOT stamped when the sibling row conflicted
            async with admin_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT payload_json
                    FROM dalton_notify_deliveries
                    WHERE execution_id = %s AND target = 'feishu:@me'
                    """,
                    (run_disagree,),
                )
                unstamped_sibling = (await cur.fetchone())["payload_json"]
            assert "reconcile_recipient_id" not in unstamped_sibling

            # 6. Unlink channel identity completely (`DELETE FROM dalton_channel_identities`):
            #    new `/plan` and `/authorize-and-claim` are denied (`not_linked`), while late completion
            #    of original `key_a` reconciles `run_main` read-only to `sent` and `dispatched`!
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    "DELETE FROM dalton_channel_identities WHERE user_id = %s",
                    (pm_uid,),
                )
                await cur.execute(
                    """
                    UPDATE dalton_notify_deliveries
                    SET status = 'pending',
                        attempt_count = 3,
                        error_code = 'delivery_uncertain'
                    WHERE execution_id = %s
                    """,
                    (run_main,),
                )

            r_plan_unlinked = await client.post(
                plan_ep,
                headers=headers,
                json={"run_id": run_main, "target": f"feishu:user:{identity_a}"},
            )
            assert r_plan_unlinked.json()["authorized"] is False
            assert r_plan_unlinked.json()["code"] == "not_linked"

            r_prog_late_a = await client.post(
                prog_ep,
                headers=headers,
                json={
                    "delivery_key": key_a,
                    "sent_chunks": 1,
                    "total_chunks": 1,
                    "platform_message_ids": ["om_late_a_ok"],
                    "status": "sent",
                },
            )
            assert r_prog_late_a.status_code == 200
            assert r_prog_late_a.json()["status"] == "sent"

            reconciled_count = await dtn_db.reconcile_uncertain_data_task_deliveries(limit=5)
            assert reconciled_count == 1

            async with admin_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT status, attempt_count, error_code FROM dalton_notify_deliveries WHERE execution_id = %s",
                    (run_main,),
                )
                assert await cur.fetchone() == {
                    "status": "sent",
                    "attempt_count": 3,
                    "error_code": None,
                }
                await cur.execute(
                    "SELECT notify_status FROM dalton_data_task_runs WHERE run_id = %s::uuid",
                    (run_main,),
                )
                assert (await cur.fetchone())["notify_status"] == "dispatched"
    finally:
        async with admin_conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM dalton_notify_deliveries WHERE execution_id = ANY(%s)",
                (all_runs,),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_deliveries WHERE run_id = ANY(%s)",
                (all_runs,),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_identities WHERE user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM dalton_data_task_runs WHERE run_id = ANY(%s::uuid[])",
                (all_runs,),
            )
            await cur.execute(
                "DELETE FROM dalton_data_task_defs WHERE job_key = 'softbank-nav-monitor'"
            )
            await cur.execute(
                "DELETE FROM user_preferences WHERE user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM dalton_credential_holder WHERE holder_user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM users WHERE user_id = %s",
                (pm_uid,),
            )
        await admin_conn.close()




@pytest.mark.asyncio
async def test_in_flight_native_cancellation_and_stale_scanner_race_preserve_uncertain_reconciliation(
    migrated_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real PostgreSQL + ASGI test: in-flight native send cancellation (scheduler & retry), stale retry scanner skip races, transient outer mark `OperationalError`, and cancellation during shielded timeout cleanup preserve `pending/delivery_uncertain` so late item completion reconciles to `sent`/`dispatched`."""
    from collections.abc import Mapping
    from src.dalton.data_jobs import scheduler as sched_mod
    from src.dalton.llm.model_prefs import (
        resolve_dalton_notify_enabled,
        resolve_dalton_notify_overrides,
        resolve_dalton_notify_routes,
        resolve_dalton_notify_targets,
    )

    dsn = migrated_dsn
    pm_uid = f"pm_cancel_race_{uuid4().hex[:10]}"
    chat_id = f"oc_cancel_race_{uuid4().hex[:10]}"
    route_target = f"feishu:chat:{chat_id}"

    run_retry_cancel = str(uuid4())
    run_sched_cancel = str(uuid4())
    run_stale_skip = str(uuid4())
    run_ordinary_skip = str(uuid4())
    run_retry_operr_sent = str(uuid4())
    run_retry_operr_unknown = str(uuid4())
    run_sched_operr_sent = str(uuid4())
    run_sched_operr_unknown = str(uuid4())
    run_sched_timeout_cancel = str(uuid4())
    all_runs = [
        run_retry_cancel,
        run_sched_cancel,
        run_stale_skip,
        run_ordinary_skip,
        run_retry_operr_sent,
        run_retry_operr_unknown,
        run_sched_operr_sent,
        run_sched_operr_unknown,
        run_sched_timeout_cancel,
    ]

    path_map = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )
    outbox_doc = {
        "text": "Cancel and stale scanner race report",
        "feishu_cards": [
            {
                "card": {
                    "schema": "2.0",
                    "header": {
                        "title": {"tag": "plain_text", "content": "Cancel Race"}
                    },
                    "body": {
                        "elements": [{"tag": "markdown", "content": "Card 0"}]
                    },
                },
                "images": [],
            }
        ],
    }
    for rid in all_runs:
        rdir = path_map.backend_run_artifacts_dir(rid)
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "outbox.json").write_text(
            json.dumps(outbox_doc),
            encoding="utf-8",
        )

    @asynccontextmanager
    async def _real_db_conn(conn: Any = None):
        if conn is not None:
            yield conn
            return
        c = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
        try:
            yield c
        finally:
            await c.close()

    async def _real_get_prefs(user_id: str) -> dict[str, Any] | None:
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as c:
            async with c.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT model_preference, other_preference FROM user_preferences WHERE user_id = %s",
                    (user_id,),
                )
                return await cur.fetchone()

    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    for mod in (dtn_db, cg_db, notify_dispatch_mod, roles_mod):
        monkeypatch.setattr(
            mod,
            "get_db_connection",
            create_autospec(mod.get_db_connection, side_effect=_real_db_conn),
        )
    monkeypatch.setattr(
        dtn_db,
        "build_path_map",
        create_autospec(dtn_db.build_path_map, return_value=path_map),
    )
    monkeypatch.setattr(
        model_prefs_mod,
        "get_user_preferences",
        create_autospec(model_prefs_mod.get_user_preferences, side_effect=_real_get_prefs),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "get_user_tier",
        create_autospec(access_tiers_mod.get_user_tier, return_value="admin"),
    )
    monkeypatch.setattr(
        cg_db,
        "get_user_tier",
        create_autospec(cg_db.get_user_tier, return_value="admin"),
    )

    real_eval_eligibility = notify_dispatch_mod.evaluate_user_notify_eligibility
    real_mark_target_delivery = notify_dispatch_mod.mark_target_delivery

    admin_conn = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
    sched_conn = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
    try:
        manifest = load_data_task_manifest()
        slot_ts = datetime(2026, 4, 15, 11, 0, tzinfo=timezone.utc)
        async with admin_conn.transaction():
            await sync_manifest_to_db(admin_conn, manifest)
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_data_task_defs
                    SET enabled = TRUE, notify_enabled = TRUE
                    WHERE job_key = 'softbank-nav-monitor'
                    """
                )
                await cur.execute(
                    """
                    INSERT INTO users (user_id, email, name, created_at, updated_at)
                    VALUES (%s, %s, 'PM Cancel Race Tester', NOW(), NOW())
                    ON CONFLICT (user_id) DO NOTHING
                    """,
                    (pm_uid, f"{pm_uid}@example.com"),
                )
                await _seed_admin_role(cur, pm_uid)
                await cur.execute(
                    """
                    INSERT INTO dalton_channel_chat_bindings (platform, chat_address, chat_name, bound_by_user_id)
                    VALUES ('feishu', %s, 'Cancel Race Group', %s)
                    """,
                    (f"feishu:{chat_id}", pm_uid),
                )
                await cur.execute(
                    """
                    INSERT INTO dalton_channel_user_settings (user_id, apps)
                    VALUES (%s, %s)
                    """,
                    (
                        pm_uid,
                        Jsonb(
                            {
                                "feishu": {
                                    "chats": {
                                        f"feishu:{chat_id}": {
                                            "name": "Cancel Race Group"
                                        }
                                    }
                                }
                            }
                        ),
                    ),
                )
                for idx, rid in enumerate(all_runs):
                    s_utc = slot_ts + timedelta(minutes=(idx + 1) * 5)
                    await cur.execute(
                        """
                        INSERT INTO dalton_data_task_runs (
                            run_id, job_key, trigger_source, scheduled_slot_utc,
                            deadline_utc, status, notify_status, outbox_payload, notify_preview, completed_at
                        )
                        VALUES (
                            %s::uuid, 'softbank-nav-monitor', 'cron', %s,
                            %s, 'succeeded', 'pending_dispatch', %s, %s, NOW()
                        )
                        """,
                        (
                            rid,
                            s_utc,
                            s_utc + timedelta(minutes=10),
                            Jsonb(outbox_doc),
                            Jsonb(outbox_doc),
                        ),
                    )
            await upsert_user_preferences(
                user_id=pm_uid,
                model_preference={
                    "dalton_notify_enabled": True,
                    "dalton_notify_targets": [route_target],
                    "dalton_notify_routes": {
                        "data:softbank-nav-monitor": [route_target],
                    },
                },
                conn=admin_conn,
            )

        app = FastAPI()
        app.include_router(dalton_router)
        headers = {"X-Service-Token": SERVICE_TOKEN}
        plan_ep = "/api/v1/dalton/channels/internal/data-task-notifications/plan"
        claim_ep = "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim"
        prog_ep = "/api/v1/dalton/channels/internal/deliveries/progress"

        async def _is_admin(_uid: str | None) -> bool:
            return True

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            # =================================================================
            # 1. 3rd retry attempt in `retry_failed_notify_deliveries` cancelled
            #    after native gateway send starts -> persists `pending/delivery_uncertain`,
            #    and late item `sent` reconciles outer delivery to `sent`/`dispatched`
            # =================================================================
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO dalton_notify_deliveries (
                        delivery_id, execution_id, automation_id, user_id,
                        channel, target, status, attempt_count, error_code, payload_json
                    )
                    VALUES (%s, %s, 'data:softbank-nav-monitor', %s, 'feishu', %s, 'failed', 2, 'ReadTimeout', %s)
                    """,
                    (
                        str(uuid4()),
                        run_retry_cancel,
                        pm_uid,
                        route_target,
                        Jsonb(
                            {
                                "route_key": "data:softbank-nav-monitor",
                                "text": "SoftBank NAV",
                                "expected_item_count": 1,
                            }
                        ),
                    ),
                )

            retry_in_flight = asyncio.Event()
            retry_block: asyncio.Future[dict[str, Any]] = (
                asyncio.get_running_loop().create_future()
            )
            claimed_retry_key: list[str] = []

            async def _cancellable_retry_gateway(
                targets: Any,
                text: str = "",
                card: dict[str, Any] | None = None,
                *,
                images: list[dict[str, Any]] | None = None,
                run_id: str | None = None,
                gateway_url: str | None = None,
                service_token: str | None = None,
                timeout_s: float | None = None,
                http_client: httpx.AsyncClient | None = None,
            ) -> dict[str, Any]:
                _ = (text, card, images, gateway_url, service_token, timeout_s, http_client)
                tgt = str(targets[0])
                r_pl = await client.post(
                    plan_ep,
                    headers=headers,
                    json={"run_id": str(run_id), "target": tgt},
                )
                assert r_pl.status_code == 200 and r_pl.json()["authorized"] is True
                d_key = r_pl.json()["items"][0]["delivery_key"]
                claimed_retry_key.append(d_key)
                r_cl = await client.post(
                    claim_ep,
                    headers=headers,
                    json={
                        "delivery_key": d_key,
                        "kind": "data_task",
                        "run_id": str(run_id),
                        "target": tgt,
                        "platform": "feishu",
                        "has_non_empty_text": True,
                        "total_chunks": 1,
                    },
                )
                assert r_cl.status_code == 200 and r_cl.json()["claim_status"] == "claimed"
                retry_in_flight.set()
                return await retry_block

            retry_task = asyncio.create_task(
                notify_dispatch_mod.retry_failed_notify_deliveries(
                    data_task_notify_fn=create_autospec(
                        ct_mod.post_data_task_gateway_notify,
                        side_effect=_cancellable_retry_gateway,
                    ),
                    resolve_enabled_fn=create_autospec(
                        resolve_dalton_notify_enabled, return_value=True
                    ),
                    resolve_overrides_fn=create_autospec(
                        resolve_dalton_notify_overrides, return_value={}
                    ),
                    resolve_targets_fn=create_autospec(
                        resolve_dalton_notify_targets, return_value=[route_target]
                    ),
                    resolve_routes_fn=create_autospec(
                        resolve_dalton_notify_routes,
                        return_value={"data:softbank-nav-monitor": [route_target]},
                    ),
                    is_admin_fn=create_autospec(_is_admin, return_value=True),
                )
            )
            await _wait_event_or_task_fail(retry_in_flight, retry_task, "retry_in_flight")
            retry_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await retry_task

            async with admin_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT status, attempt_count, error_code
                    FROM dalton_notify_deliveries
                    WHERE execution_id = %s
                    """,
                    (run_retry_cancel,),
                )
                assert await cur.fetchone() == {
                    "status": "pending",
                    "attempt_count": 3,
                    "error_code": "delivery_uncertain",
                }

            # Late item `sent` arrives from gateway and reconciles outer delivery to `sent`/`dispatched`
            r_prog_retry = await client.post(
                prog_ep,
                headers=headers,
                json={
                    "delivery_key": claimed_retry_key[0],
                    "sent_chunks": 1,
                    "total_chunks": 1,
                    "platform_message_ids": ["om_retry_cancel_late_ok"],
                    "status": "sent",
                },
            )
            assert r_prog_retry.status_code == 200
            assert await dtn_db.reconcile_uncertain_data_task_deliveries(limit=10) == 1

            async with admin_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT status, attempt_count, error_code
                    FROM dalton_notify_deliveries
                    WHERE execution_id = %s
                    """,
                    (run_retry_cancel,),
                )
                assert await cur.fetchone() == {
                    "status": "sent",
                    "attempt_count": 3,
                    "error_code": None,
                }
                await cur.execute(
                    "SELECT notify_status FROM dalton_data_task_runs WHERE run_id = %s::uuid",
                    (run_retry_cancel,),
                )
                assert (await cur.fetchone())["notify_status"] == "dispatched"

            # =================================================================
            # 2. Initial scheduler dispatch (`dispatch_data_task_run_notification`)
            #    cancelled after native gateway send starts -> persists `pending/delivery_uncertain`
            #    and late item `sent` reconciles outer delivery to `sent`/`dispatched`
            # =================================================================
            sched_in_flight = asyncio.Event()
            sched_block: asyncio.Future[dict[str, Any]] = (
                asyncio.get_running_loop().create_future()
            )
            claimed_sched_key: list[str] = []

            async def _cancellable_sched_gateway(
                targets: Any,
                text: str = "",
                card: dict[str, Any] | None = None,
                *,
                images: list[dict[str, Any]] | None = None,
                run_id: str | None = None,
                gateway_url: str | None = None,
                service_token: str | None = None,
                timeout_s: float | None = None,
                http_client: httpx.AsyncClient | None = None,
            ) -> dict[str, Any]:
                _ = (text, card, images, gateway_url, service_token, timeout_s, http_client)
                tgt = str(targets[0])
                r_pl = await client.post(
                    plan_ep,
                    headers=headers,
                    json={"run_id": str(run_id), "target": tgt},
                )
                assert r_pl.status_code == 200 and r_pl.json()["authorized"] is True
                d_key = r_pl.json()["items"][0]["delivery_key"]
                claimed_sched_key.append(d_key)
                r_cl = await client.post(
                    claim_ep,
                    headers=headers,
                    json={
                        "delivery_key": d_key,
                        "kind": "data_task",
                        "run_id": str(run_id),
                        "target": tgt,
                        "platform": "feishu",
                        "has_non_empty_text": True,
                        "total_chunks": 1,
                    },
                )
                assert r_cl.status_code == 200 and r_cl.json()["claim_status"] == "claimed"
                sched_in_flight.set()
                return await sched_block

            monkeypatch.setattr(
                sched_mod,
                "post_data_task_gateway_notify",
                create_autospec(
                    ct_mod.post_data_task_gateway_notify,
                    side_effect=_cancellable_sched_gateway,
                ),
            )
            monkeypatch.setattr(
                sched_mod,
                "check_scheduler_lock",
                create_autospec(sched_mod.check_scheduler_lock, return_value=None),
            )

            sched_task = asyncio.create_task(
                sched_mod.dispatch_data_task_run_notification(
                    sched_conn,
                    lock_conn=sched_conn,
                    run_id=run_sched_cancel,
                    job_key="softbank-nav-monitor",
                    db_outbox_payload=outbox_doc,
                    path_map=path_map,
                    evaluate_eligibility_fn=create_autospec(
                        notify_dispatch_mod.evaluate_user_notify_eligibility,
                        return_value=(True, None, [route_target]),
                    ),
                    post_notify_fn=sched_mod.post_data_task_gateway_notify,
                )
            )
            await _wait_event_or_task_fail(sched_in_flight, sched_task, "sched_in_flight")
            sched_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sched_task

            async with admin_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT status, attempt_count, error_code
                    FROM dalton_notify_deliveries
                    WHERE execution_id = %s
                    """,
                    (run_sched_cancel,),
                )
                assert await cur.fetchone() == {
                    "status": "pending",
                    "attempt_count": 1,
                    "error_code": "delivery_uncertain",
                }

            r_prog_sched = await client.post(
                prog_ep,
                headers=headers,
                json={
                    "delivery_key": claimed_sched_key[0],
                    "sent_chunks": 1,
                    "total_chunks": 1,
                    "platform_message_ids": ["om_sched_cancel_late_ok"],
                    "status": "sent",
                },
            )
            assert r_prog_sched.status_code == 200
            assert await dtn_db.reconcile_uncertain_data_task_deliveries(limit=10) == 1

            async with admin_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT status, attempt_count, error_code
                    FROM dalton_notify_deliveries
                    WHERE execution_id = %s
                    """,
                    (run_sched_cancel,),
                )
                assert await cur.fetchone() == {
                    "status": "sent",
                    "attempt_count": 1,
                    "error_code": None,
                }
                await cur.execute(
                    "SELECT notify_status FROM dalton_data_task_runs WHERE run_id = %s::uuid",
                    (run_sched_cancel,),
                )
                assert (await cur.fetchone())["notify_status"] == "dispatched"

            # =================================================================
            # 3. Stale retry scanner skip race: Scanner B selects `failed` row at
            #    attempt_count=2, pauses at eligibility check while Worker A claims
            #    attempt 3 and saves `pending/delivery_uncertain`; Scanner B then
            #    evaluates `target_removed` -> must NOT overwrite `pending/delivery_uncertain`!
            # =================================================================
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO dalton_notify_deliveries (
                        delivery_id, execution_id, automation_id, user_id,
                        channel, target, status, attempt_count, error_code, payload_json
                    )
                    VALUES (%s, %s, 'data:softbank-nav-monitor', %s, 'feishu', %s, 'failed', 2, 'ReadTimeout', %s)
                    """,
                    (
                        str(uuid4()),
                        run_stale_skip,
                        pm_uid,
                        route_target,
                        Jsonb(
                            {
                                "route_key": "data:softbank-nav-monitor",
                                "text": "SoftBank NAV",
                                "expected_item_count": 1,
                            }
                        ),
                    ),
                )

            scanner_at_eval = asyncio.Event()
            release_scanner = asyncio.Event()

            async def _interleaved_eval(
                user_id: str | None,
                automation: Mapping[str, Any] | None,
                *,
                target: str | None = None,
                include_chat_targets: bool | None = None,
                allow_personal_dm_redirect: bool = False,
                execution_delivery: Any = None,
                execution_delivery_result: Any = None,
                conn: Any = None,
                cached: bool = True,
                resolve_enabled_fn: Any = None,
                resolve_overrides_fn: Any = None,
                resolve_targets_fn: Any = None,
                resolve_routes_fn: Any = None,
                is_admin_fn: Any = None,
                resolve_active_weixin_targets_fn: Any = None,
            ) -> tuple[bool, str | None, list[str]]:
                _ = (
                    user_id,
                    automation,
                    target,
                    include_chat_targets,
                    allow_personal_dm_redirect,
                    execution_delivery,
                    execution_delivery_result,
                    conn,
                    cached,
                    resolve_enabled_fn,
                    resolve_overrides_fn,
                    resolve_targets_fn,
                    resolve_routes_fn,
                    is_admin_fn,
                    resolve_active_weixin_targets_fn,
                )
                scanner_at_eval.set()
                await release_scanner.wait()
                return False, "target_removed", []

            monkeypatch.setattr(
                notify_dispatch_mod,
                "evaluate_user_notify_eligibility",
                create_autospec(
                    real_eval_eligibility,
                    side_effect=_interleaved_eval,
                ),
            )

            stale_scanner_task = asyncio.create_task(
                notify_dispatch_mod.retry_failed_notify_deliveries(
                    resolve_enabled_fn=create_autospec(
                        resolve_dalton_notify_enabled, return_value=True
                    ),
                    resolve_overrides_fn=create_autospec(
                        resolve_dalton_notify_overrides, return_value={}
                    ),
                    resolve_targets_fn=create_autospec(
                        resolve_dalton_notify_targets, return_value=[]
                    ),
                    resolve_routes_fn=create_autospec(
                        resolve_dalton_notify_routes, return_value={}
                    ),
                    is_admin_fn=create_autospec(_is_admin, return_value=True),
                )
            )
            await _wait_event_or_task_fail(scanner_at_eval, stale_scanner_task, "scanner_at_eval")

            # Worker A claims `run_stale_skip` (attempt 3), claims item 0 via `/authorize-and-claim`,
            # and saves `status='pending', error_code='delivery_uncertain'`
            r_pl_stale = await client.post(
                plan_ep,
                headers=headers,
                json={"run_id": run_stale_skip, "target": route_target},
            )
            assert r_pl_stale.status_code == 200 and r_pl_stale.json()["authorized"] is True
            stale_key = r_pl_stale.json()["items"][0]["delivery_key"]

            async with admin_conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_notify_deliveries
                    SET status = 'pending',
                        attempt_count = 3,
                        error_code = 'delivery_uncertain',
                        updated_at = NOW()
                    WHERE execution_id = %s
                    """,
                    (run_stale_skip,),
                )

            r_cl_stale = await client.post(
                claim_ep,
                headers=headers,
                json={
                    "delivery_key": stale_key,
                    "kind": "data_task",
                    "run_id": run_stale_skip,
                    "target": route_target,
                    "platform": "feishu",
                    "has_non_empty_text": True,
                    "total_chunks": 1,
                },
            )
            assert r_cl_stale.status_code == 200 and r_cl_stale.json()["claim_status"] == "claimed"

            # Release stale Scanner B -> its `skipped/target_removed` UPDATE must match 0 rows!
            release_scanner.set()
            await stale_scanner_task

            async with admin_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT status, attempt_count, error_code
                    FROM dalton_notify_deliveries
                    WHERE execution_id = %s
                    """,
                    (run_stale_skip,),
                )
                assert await cur.fetchone() == {
                    "status": "pending",
                    "attempt_count": 3,
                    "error_code": "delivery_uncertain",
                }

            # Late item completion reconciles `run_stale_skip` to `sent` and `dispatched`
            r_prog_stale = await client.post(
                prog_ep,
                headers=headers,
                json={
                    "delivery_key": stale_key,
                    "sent_chunks": 1,
                    "total_chunks": 1,
                    "platform_message_ids": ["om_stale_race_late_ok"],
                    "status": "sent",
                },
            )
            assert r_prog_stale.status_code == 200
            assert await dtn_db.reconcile_uncertain_data_task_deliveries(limit=10) == 1

            async with admin_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT status, attempt_count, error_code
                    FROM dalton_notify_deliveries
                    WHERE execution_id = %s
                    """,
                    (run_stale_skip,),
                )
                assert await cur.fetchone() == {
                    "status": "sent",
                    "attempt_count": 3,
                    "error_code": None,
                }
                await cur.execute(
                    "SELECT notify_status FROM dalton_data_task_runs WHERE run_id = %s::uuid",
                    (run_stale_skip,),
                )
                assert (await cur.fetchone())["notify_status"] == "dispatched"

            # =================================================================
            # 4. Ordinary unmodified `failed` row when `target_removed` is returned
            #    still transitions to `status='skipped', error_code='target_removed'`
            # =================================================================
            monkeypatch.setattr(
                notify_dispatch_mod,
                "evaluate_user_notify_eligibility",
                real_eval_eligibility,
            )
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO dalton_notify_deliveries (
                        delivery_id, execution_id, automation_id, user_id,
                        channel, target, status, attempt_count, error_code, payload_json
                    )
                    VALUES (%s, %s, 'data:softbank-nav-monitor', %s, 'feishu', %s, 'failed', 1, 'ConnectError', %s)
                    """,
                    (
                        str(uuid4()),
                        run_ordinary_skip,
                        pm_uid,
                        route_target,
                        Jsonb({"route_key": "data:softbank-nav-monitor", "text": "SoftBank NAV"}),
                    ),
                )

            await notify_dispatch_mod.retry_failed_notify_deliveries(
                resolve_enabled_fn=create_autospec(
                    resolve_dalton_notify_enabled, return_value=True
                ),
                resolve_overrides_fn=create_autospec(
                    resolve_dalton_notify_overrides, return_value={}
                ),
                resolve_targets_fn=create_autospec(
                    resolve_dalton_notify_targets, return_value=[]
                ),
                resolve_routes_fn=create_autospec(
                    resolve_dalton_notify_routes, return_value={}
                ),
                is_admin_fn=create_autospec(_is_admin, return_value=True),
            )

            async with admin_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT status, attempt_count, error_code
                    FROM dalton_notify_deliveries
                    WHERE execution_id = %s
                    """,
                    (run_ordinary_skip,),
                )
                assert await cur.fetchone() == {
                    "status": "skipped",
                    "attempt_count": 1,
                    "error_code": "target_removed",
                }

            # =================================================================
            # 5. Transient `psycopg.OperationalError` on the first outer `mark_target_delivery`
            #    after native `sent` and after native `unknown` on retry attempt 3 and initial
            #    scheduler dispatch -> preserves `pending/delivery_uncertain`, and late item
            #    completion reconciles outer delivery to `sent` and run to `dispatched`
            # =================================================================
            for mode, retry_run_id in (
                ("sent", run_retry_operr_sent),
                ("unknown", run_retry_operr_unknown),
            ):
                async with admin_conn.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO dalton_notify_deliveries (
                            delivery_id, execution_id, automation_id, user_id,
                            channel, target, status, attempt_count, error_code, payload_json
                        )
                        VALUES (%s, %s, 'data:softbank-nav-monitor', %s, 'feishu', %s, 'failed', 2, 'ReadTimeout', %s)
                        """,
                        (
                            str(uuid4()),
                            retry_run_id,
                            pm_uid,
                            route_target,
                            Jsonb(
                                {
                                    "route_key": "data:softbank-nav-monitor",
                                    "text": "SoftBank NAV",
                                    "expected_item_count": 1,
                                    **outbox_doc,
                                }
                            ),
                        ),
                    )

                retry_op_key: list[str] = []

                async def _retry_operr_sender(
                    targets: Any,
                    text: str = "",
                    card: dict[str, Any] | None = None,
                    *,
                    images: list[dict[str, Any]] | None = None,
                    run_id: str | None = None,
                    gateway_url: str | None = None,
                    service_token: str | None = None,
                    timeout_s: float | None = None,
                    http_client: httpx.AsyncClient | None = None,
                    _mode: str = mode,
                    _keys: list[str] = retry_op_key,
                ) -> dict[str, Any]:
                    _ = (text, card, images, gateway_url, service_token, timeout_s, http_client)
                    tgt = str(targets[0])
                    r_pl = await client.post(
                        plan_ep,
                        headers=headers,
                        json={"run_id": str(run_id), "target": tgt},
                    )
                    assert r_pl.status_code == 200 and r_pl.json()["authorized"] is True
                    d_key = r_pl.json()["items"][0]["delivery_key"]
                    _keys.append(d_key)
                    r_cl = await client.post(
                        claim_ep,
                        headers=headers,
                        json={
                            "delivery_key": d_key,
                            "kind": "data_task",
                            "run_id": str(run_id),
                            "target": tgt,
                            "platform": "feishu",
                            "has_non_empty_text": True,
                            "total_chunks": 1,
                        },
                    )
                    assert r_cl.status_code == 200 and r_cl.json()["claim_status"] == "claimed"
                    r_pr = await client.post(
                        prog_ep,
                        headers=headers,
                        json={
                            "delivery_key": d_key,
                            "sent_chunks": 1 if _mode == "sent" else 0,
                            "total_chunks": 1,
                            "platform_message_ids": ["om_retry_operr"] if _mode == "sent" else [],
                            "status": "sent" if _mode == "sent" else "in_flight",
                            "error_code": None if _mode == "sent" else "delivery_uncertain",
                        },
                    )
                    assert r_pr.status_code == 200
                    if _mode == "sent":
                        return {
                            "ok": True,
                            "status_code": 200,
                            "status": "sent",
                            "results": [{"target": tgt, "ok": True, "status": "sent"}],
                        }
                    return {
                        "ok": False,
                        "status_code": 200,
                        "status": "unknown",
                        "uncertain": True,
                        "error_code": "delivery_uncertain",
                        "results": [
                            {
                                "target": tgt,
                                "ok": False,
                                "status": "unknown",
                                "uncertain": True,
                                "error": "delivery_uncertain",
                            }
                        ],
                    }

                flaky_calls = {"n": 0}

                async def _flaky_real_mark(*args: Any, **kwargs: Any) -> bool:
                    flaky_calls["n"] += 1
                    if flaky_calls["n"] == 1:
                        raise psycopg.OperationalError("simulated transient outer mark failure")
                    return await real_mark_target_delivery(*args, **kwargs)

                await notify_dispatch_mod.retry_failed_notify_deliveries(
                    data_task_notify_fn=create_autospec(
                        ct_mod.post_data_task_gateway_notify,
                        side_effect=_retry_operr_sender,
                    ),
                    mark_delivery_fn=create_autospec(
                        real_mark_target_delivery,
                        side_effect=_flaky_real_mark,
                    ),
                    resolve_enabled_fn=create_autospec(
                        resolve_dalton_notify_enabled, return_value=True
                    ),
                    resolve_overrides_fn=create_autospec(
                        resolve_dalton_notify_overrides, return_value={}
                    ),
                    resolve_targets_fn=create_autospec(
                        resolve_dalton_notify_targets, return_value=[route_target]
                    ),
                    resolve_routes_fn=create_autospec(
                        resolve_dalton_notify_routes,
                        return_value={"data:softbank-nav-monitor": [route_target]},
                    ),
                    is_admin_fn=create_autospec(_is_admin, return_value=True),
                )

                async with admin_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        """
                        SELECT status, attempt_count, error_code
                        FROM dalton_notify_deliveries
                        WHERE execution_id = %s
                        """,
                        (retry_run_id,),
                    )
                    assert await cur.fetchone() == {
                        "status": "pending",
                        "attempt_count": 3,
                        "error_code": "delivery_uncertain",
                    }

                if mode == "unknown":
                    r_pr_late = await client.post(
                        prog_ep,
                        headers=headers,
                        json={
                            "delivery_key": retry_op_key[0],
                            "sent_chunks": 1,
                            "total_chunks": 1,
                            "platform_message_ids": ["om_retry_operr_late"],
                            "status": "sent",
                        },
                    )
                    assert r_pr_late.status_code == 200

                assert await dtn_db.reconcile_uncertain_data_task_deliveries(limit=10) == 1
                async with admin_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        """
                        SELECT status, attempt_count, error_code
                        FROM dalton_notify_deliveries
                        WHERE execution_id = %s
                        """,
                        (retry_run_id,),
                    )
                    assert await cur.fetchone() == {
                        "status": "sent",
                        "attempt_count": 3,
                        "error_code": None,
                    }
                    await cur.execute(
                        "SELECT notify_status FROM dalton_data_task_runs WHERE run_id = %s::uuid",
                        (retry_run_id,),
                    )
                    assert (await cur.fetchone())["notify_status"] == "dispatched"

            for mode, sched_op_run_id in (
                ("sent", run_sched_operr_sent),
                ("unknown", run_sched_operr_unknown),
            ):
                sched_op_key: list[str] = []

                async def _sched_operr_sender(
                    targets: Any,
                    text: str = "",
                    card: dict[str, Any] | None = None,
                    *,
                    images: list[dict[str, Any]] | None = None,
                    run_id: str | None = None,
                    gateway_url: str | None = None,
                    service_token: str | None = None,
                    timeout_s: float | None = None,
                    http_client: httpx.AsyncClient | None = None,
                    _mode: str = mode,
                    _keys: list[str] = sched_op_key,
                ) -> dict[str, Any]:
                    _ = (text, card, images, gateway_url, service_token, timeout_s, http_client)
                    tgt = str(targets[0])
                    r_pl = await client.post(
                        plan_ep,
                        headers=headers,
                        json={"run_id": str(run_id), "target": tgt},
                    )
                    assert r_pl.status_code == 200 and r_pl.json()["authorized"] is True
                    d_key = r_pl.json()["items"][0]["delivery_key"]
                    _keys.append(d_key)
                    r_cl = await client.post(
                        claim_ep,
                        headers=headers,
                        json={
                            "delivery_key": d_key,
                            "kind": "data_task",
                            "run_id": str(run_id),
                            "target": tgt,
                            "platform": "feishu",
                            "has_non_empty_text": True,
                            "total_chunks": 1,
                        },
                    )
                    assert r_cl.status_code == 200 and r_cl.json()["claim_status"] == "claimed"
                    r_pr = await client.post(
                        prog_ep,
                        headers=headers,
                        json={
                            "delivery_key": d_key,
                            "sent_chunks": 1 if _mode == "sent" else 0,
                            "total_chunks": 1,
                            "platform_message_ids": ["om_sched_operr"] if _mode == "sent" else [],
                            "status": "sent" if _mode == "sent" else "in_flight",
                            "error_code": None if _mode == "sent" else "delivery_uncertain",
                        },
                    )
                    assert r_pr.status_code == 200
                    if _mode == "sent":
                        return {
                            "ok": True,
                            "status_code": 200,
                            "status": "sent",
                            "results": [{"target": tgt, "ok": True, "status": "sent"}],
                        }
                    return {
                        "ok": False,
                        "status_code": 200,
                        "status": "unknown",
                        "uncertain": True,
                        "error_code": "delivery_uncertain",
                        "results": [
                            {
                                "target": tgt,
                                "ok": False,
                                "status": "unknown",
                                "uncertain": True,
                                "error": "delivery_uncertain",
                            }
                        ],
                    }

                sched_flaky_calls = {"n": 0}

                async def _sched_flaky_real_mark(*args: Any, **kwargs: Any) -> bool:
                    sched_flaky_calls["n"] += 1
                    if sched_flaky_calls["n"] == 1:
                        raise psycopg.OperationalError("simulated transient scheduler mark failure")
                    return await real_mark_target_delivery(*args, **kwargs)

                sched_status = await sched_mod.dispatch_data_task_run_notification(
                    sched_conn,
                    lock_conn=sched_conn,
                    run_id=sched_op_run_id,
                    job_key="softbank-nav-monitor",
                    db_outbox_payload=outbox_doc,
                    path_map=path_map,
                    evaluate_eligibility_fn=create_autospec(
                        real_eval_eligibility,
                        return_value=(True, None, [route_target]),
                    ),
                    post_notify_fn=create_autospec(
                        ct_mod.post_data_task_gateway_notify,
                        side_effect=_sched_operr_sender,
                    ),
                    mark_target_fn=create_autospec(
                        real_mark_target_delivery,
                        side_effect=_sched_flaky_real_mark,
                    ),
                )
                assert sched_status == "pending_dispatch"

                async with admin_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        """
                        SELECT status, attempt_count, error_code
                        FROM dalton_notify_deliveries
                        WHERE execution_id = %s
                        """,
                        (sched_op_run_id,),
                    )
                    assert await cur.fetchone() == {
                        "status": "pending",
                        "attempt_count": 1,
                        "error_code": "delivery_uncertain",
                    }

                if mode == "unknown":
                    r_pr_sched_late = await client.post(
                        prog_ep,
                        headers=headers,
                        json={
                            "delivery_key": sched_op_key[0],
                            "sent_chunks": 1,
                            "total_chunks": 1,
                            "platform_message_ids": ["om_sched_operr_late"],
                            "status": "sent",
                        },
                    )
                    assert r_pr_sched_late.status_code == 200

                assert await dtn_db.reconcile_uncertain_data_task_deliveries(limit=10) == 1
                async with admin_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        """
                        SELECT status, attempt_count, error_code
                        FROM dalton_notify_deliveries
                        WHERE execution_id = %s
                        """,
                        (sched_op_run_id,),
                    )
                    assert await cur.fetchone() == {
                        "status": "sent",
                        "attempt_count": 1,
                        "error_code": None,
                    }
                    await cur.execute(
                        "SELECT notify_status FROM dalton_data_task_runs WHERE run_id = %s::uuid",
                        (sched_op_run_id,),
                    )
                    assert (await cur.fetchone())["notify_status"] == "dispatched"

            # =================================================================
            # 6. Scheduler native sender raises `httpx.ReadTimeout`, real uncertain-state
            #    write is held by an event, caller task is cancelled while awaiting
            #    `_shielded_mark_uncertain`, then write is released -> durable row remains
            #    `pending/delivery_uncertain`, `CancelledError` propagates, and late `sent`
            #    reconciles to `sent`/`dispatched`
            # =================================================================
            tc_claimed_key: list[str] = []

            async def _timeout_sched_gateway(
                targets: Any,
                text: str = "",
                card: dict[str, Any] | None = None,
                *,
                images: list[dict[str, Any]] | None = None,
                run_id: str | None = None,
                gateway_url: str | None = None,
                service_token: str | None = None,
                timeout_s: float | None = None,
                http_client: httpx.AsyncClient | None = None,
            ) -> dict[str, Any]:
                _ = (text, card, images, gateway_url, service_token, timeout_s, http_client)
                tgt = str(targets[0])
                r_pl = await client.post(
                    plan_ep,
                    headers=headers,
                    json={"run_id": str(run_id), "target": tgt},
                )
                assert r_pl.status_code == 200 and r_pl.json()["authorized"] is True
                d_key = r_pl.json()["items"][0]["delivery_key"]
                tc_claimed_key.append(d_key)
                r_cl = await client.post(
                    claim_ep,
                    headers=headers,
                    json={
                        "delivery_key": d_key,
                        "kind": "data_task",
                        "run_id": str(run_id),
                        "target": tgt,
                        "platform": "feishu",
                        "has_non_empty_text": True,
                        "total_chunks": 1,
                    },
                )
                assert r_cl.status_code == 200 and r_cl.json()["claim_status"] == "claimed"
                raise httpx.ReadTimeout("gateway read timed out after item claim")

            mark_write_entered = asyncio.Event()
            release_mark_write = asyncio.Event()

            async def _held_real_mark(*args: Any, **kwargs: Any) -> bool:
                mark_write_entered.set()
                await release_mark_write.wait()
                return await real_mark_target_delivery(*args, **kwargs)

            tc_sched_task = asyncio.create_task(
                sched_mod.dispatch_data_task_run_notification(
                    sched_conn,
                    lock_conn=sched_conn,
                    run_id=run_sched_timeout_cancel,
                    job_key="softbank-nav-monitor",
                    db_outbox_payload=outbox_doc,
                    path_map=path_map,
                    evaluate_eligibility_fn=create_autospec(
                        real_eval_eligibility,
                        return_value=(True, None, [route_target]),
                    ),
                    post_notify_fn=create_autospec(
                        ct_mod.post_data_task_gateway_notify,
                        side_effect=_timeout_sched_gateway,
                    ),
                    mark_target_fn=create_autospec(
                        real_mark_target_delivery,
                        side_effect=_held_real_mark,
                    ),
                )
            )
            await _wait_event_or_task_fail(mark_write_entered, tc_sched_task, "mark_write_entered")
            tc_sched_task.cancel()
            await asyncio.sleep(0)
            release_mark_write.set()
            with pytest.raises(asyncio.CancelledError):
                await tc_sched_task

            async with admin_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT status, attempt_count, error_code
                    FROM dalton_notify_deliveries
                    WHERE execution_id = %s
                    """,
                    (run_sched_timeout_cancel,),
                )
                assert await cur.fetchone() == {
                    "status": "pending",
                    "attempt_count": 1,
                    "error_code": "delivery_uncertain",
                }

            r_pr_tc = await client.post(
                prog_ep,
                headers=headers,
                json={
                    "delivery_key": tc_claimed_key[0],
                    "sent_chunks": 1,
                    "total_chunks": 1,
                    "platform_message_ids": ["om_tc_late_ok"],
                    "status": "sent",
                },
            )
            assert r_pr_tc.status_code == 200
            assert await dtn_db.reconcile_uncertain_data_task_deliveries(limit=10) == 1

            async with admin_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT status, attempt_count, error_code
                    FROM dalton_notify_deliveries
                    WHERE execution_id = %s
                    """,
                    (run_sched_timeout_cancel,),
                )
                assert await cur.fetchone() == {
                    "status": "sent",
                    "attempt_count": 1,
                    "error_code": None,
                }
                await cur.execute(
                    "SELECT notify_status FROM dalton_data_task_runs WHERE run_id = %s::uuid",
                    (run_sched_timeout_cancel,),
                )
                assert (await cur.fetchone())["notify_status"] == "dispatched"
    finally:
        async with admin_conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM dalton_notify_deliveries WHERE execution_id = ANY(%s)",
                (all_runs,),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_deliveries WHERE run_id = ANY(%s)",
                (all_runs,),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_chat_bindings WHERE chat_address = %s",
                (f"feishu:{chat_id}",),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_user_settings WHERE user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM dalton_data_task_runs WHERE run_id = ANY(%s::uuid[])",
                (all_runs,),
            )
            await cur.execute(
                "DELETE FROM dalton_data_task_defs WHERE job_key = 'softbank-nav-monitor'"
            )
            await cur.execute(
                "DELETE FROM user_preferences WHERE user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM dalton_credential_holder WHERE holder_user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM users WHERE user_id = %s",
                (pm_uid,),
            )
        await sched_conn.close()
        await admin_conn.close()


@pytest.mark.asyncio
async def test_recover_completed_items_without_uncertainty_marker_and_after_attempts_exhausted_db(
    migrated_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real PostgreSQL verification for Part A (recover outer completion from persisted original-identity `sent` items):
    1. When outer row is `pending / error_code=NULL / attempt_count=3` and all expected items for the original
       recipient are durably `sent` in `dalton_channel_deliveries`, both `reconcile_uncertain_data_task_deliveries`
       and `retry_failed_notify_deliveries` (including its pre-exhaustion / pre-revocation check) recover the
       outer row to `status='sent', error_code=NULL, attempt_count=3` and the run to `notify_status='dispatched'`
       with 0 send calls.
    2. When items are incomplete (`in_flight`), reconciliation does not recover (even if another recipient has
       `sent` rows), and `retry_failed_notify_deliveries` transitions stale `pending/NULL/attempt_count=3` to
       `status='failed', error_code='attempts_exhausted'`; when the original recipient's items subsequently
       become `sent`, reconciliation recovers the `failed/attempts_exhausted` row to `sent` (`error_code=NULL`,
       `attempt_count=3`) and the run to `dispatched` with 0 send calls.
    """
    dsn = migrated_dsn
    pm_uid = f"pm-rec-a-{uuid4().hex[:8]}"
    orig_open_id = f"ou_rec_orig_{uuid4().hex[:6]}"
    other_open_id = f"ou_rec_other_{uuid4().hex[:6]}"
    target = "feishu:@me"

    run_ready_reconcile = str(uuid4())
    run_ready_retry = str(uuid4())
    run_ready_per_row = str(uuid4())
    run_late_exhausted = str(uuid4())
    all_runs = [
        run_ready_reconcile,
        run_ready_retry,
        run_ready_per_row,
        run_late_exhausted,
    ]

    path_map = build_path_map(
        host_var_dir=tmp_path / "reca_h_var",
        backend_var_dir=tmp_path / "reca_b_var",
    )
    outbox_doc = {
        "text": "Part A recovery report",
        "items": [
            {"index": 0, "text": "Item 0"},
            {"index": 1, "text": "Item 1"},
        ],
    }
    for rid in all_runs:
        rdir = path_map.backend_run_artifacts_dir(rid)
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "outbox.json").write_text(json.dumps(outbox_doc), encoding="utf-8")

    @asynccontextmanager
    async def _real_db_conn(conn: Any = None):
        if conn is not None:
            yield conn
            return
        c = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
        try:
            yield c
        finally:
            await c.close()

    async def _real_get_prefs(user_id: str) -> dict[str, Any] | None:
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as c:
            async with c.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT model_preference, other_preference FROM user_preferences WHERE user_id = %s",
                    (user_id,),
                )
                return await cur.fetchone()

    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    for mod in (dtn_db, cg_db, notify_dispatch_mod, roles_mod):
        monkeypatch.setattr(
            mod,
            "get_db_connection",
            create_autospec(mod.get_db_connection, side_effect=_real_db_conn),
        )
    monkeypatch.setattr(
        dtn_db,
        "build_path_map",
        create_autospec(dtn_db.build_path_map, return_value=path_map),
    )
    monkeypatch.setattr(
        model_prefs_mod,
        "get_user_preferences",
        create_autospec(model_prefs_mod.get_user_preferences, side_effect=_real_get_prefs),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "get_user_tier",
        create_autospec(access_tiers_mod.get_user_tier, return_value="admin"),
    )

    def _keys_for(rid: str, recipient: str) -> list[str]:
        return [
            dtn_db.build_data_task_item_delivery_key(
                run_id=rid,
                platform="feishu",
                recipient_id=recipient,
                item_index=0,
            ),
            dtn_db.build_data_task_item_delivery_key(
                run_id=rid,
                platform="feishu",
                recipient_id=recipient,
                item_index=1,
            ),
        ]

    admin_conn = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
    try:
        manifest = load_data_task_manifest()
        slot_base = datetime(2026, 11, 10, 14, 0, tzinfo=timezone.utc)
        async with admin_conn.transaction():
            await sync_manifest_to_db(admin_conn, manifest)
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_data_task_defs
                    SET enabled = TRUE, notify_enabled = TRUE
                    WHERE job_key = 'softbank-nav-monitor'
                    """
                )
                await cur.execute(
                    """
                    INSERT INTO users (user_id, email, name, created_at, updated_at)
                    VALUES (%s, %s, %s, NOW(), NOW())
                    ON CONFLICT (user_id) DO NOTHING
                    """,
                    (pm_uid, f"{pm_uid}@synth.local", pm_uid),
                )
                await _seed_admin_role(cur, pm_uid)
                await cur.execute(
                    """
                    INSERT INTO dalton_channel_identities (user_id, platform, platform_user_id)
                    VALUES (%s, 'feishu', %s)
                    """,
                    (pm_uid, orig_open_id),
                )

                for idx, rid in enumerate(all_runs):
                    s_utc = slot_base + timedelta(minutes=idx * 5)
                    keys_orig = _keys_for(rid, orig_open_id)
                    meta = dtn_db.build_reconcile_identity_metadata(
                        platform="feishu",
                        recipient_id=orig_open_id,
                        canonical_target_address=target,
                        delivery_keys=keys_orig,
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_data_task_runs (
                            run_id, job_key, generation, trigger_source,
                            scheduled_slot_utc, deadline_utc, status,
                            outbox_payload, notify_status
                        )
                        VALUES (%s::uuid, 'softbank-nav-monitor', 1, 'cron', %s, %s, 'succeeded', %s, 'pending_dispatch')
                        """,
                        (rid, s_utc, s_utc + timedelta(minutes=10), Jsonb(outbox_doc)),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_notify_deliveries (
                            delivery_id, execution_id, automation_id, user_id,
                            channel, target, status, attempt_count, error_code,
                            payload_json, created_at, updated_at
                        )
                        VALUES (
                            %s, %s, 'data:softbank-nav-monitor', %s,
                            'feishu', %s, 'pending', 3, NULL,
                            %s, NOW() - INTERVAL '25 minutes', NOW() - INTERVAL '25 minutes'
                        )
                        """,
                        (
                            str(uuid4()),
                            rid,
                            pm_uid,
                            target,
                            Jsonb({"route_key": "data:softbank-nav-monitor", "text": "Part A", **meta}),
                        ),
                    )

                # Seed `sent` items for `run_ready_reconcile`, `run_ready_retry`, and `run_ready_per_row`
                for rid in (run_ready_reconcile, run_ready_retry, run_ready_per_row):
                    for k in _keys_for(rid, orig_open_id):
                        await cur.execute(
                            """
                            INSERT INTO dalton_channel_deliveries (
                                delivery_key, kind, user_id, run_id, execution_id,
                                is_current, has_non_empty_text, platform, target_address,
                                status, total_chunks, sent_chunks, created_at, updated_at
                            )
                            VALUES (%s, 'data_task', %s, %s, %s::uuid, FALSE, TRUE, 'feishu', %s, 'sent', 1, 1, NOW(), NOW())
                            """,
                            (k, pm_uid, rid, rid, target),
                        )

                # Seed incomplete items for `run_late_exhausted` (item 0 `sent`, item 1 `in_flight`),
                # plus `sent` items for a wrong recipient (`other_open_id`)
                late_orig_keys = _keys_for(run_late_exhausted, orig_open_id)
                late_other_keys = _keys_for(run_late_exhausted, other_open_id)
                await cur.execute(
                    """
                    INSERT INTO dalton_channel_deliveries (
                        delivery_key, kind, user_id, run_id, execution_id,
                        is_current, has_non_empty_text, platform, target_address,
                        status, total_chunks, sent_chunks, created_at, updated_at
                    )
                    VALUES
                    (%s, 'data_task', %s, %s, %s::uuid, FALSE, TRUE, 'feishu', %s, 'sent', 1, 1, NOW(), NOW()),
                    (%s, 'data_task', %s, %s, %s::uuid, FALSE, TRUE, 'feishu', %s, 'in_flight', 1, 0, NOW(), NOW()),
                    (%s, 'data_task', %s, %s, %s::uuid, FALSE, TRUE, 'feishu', %s, 'sent', 1, 1, NOW(), NOW()),
                    (%s, 'data_task', %s, %s, %s::uuid, FALSE, TRUE, 'feishu', %s, 'sent', 1, 1, NOW(), NOW())
                    """,
                    (
                        late_orig_keys[0], pm_uid, run_late_exhausted, run_late_exhausted, target,
                        late_orig_keys[1], pm_uid, run_late_exhausted, run_late_exhausted, target,
                        late_other_keys[0], pm_uid, run_late_exhausted, run_late_exhausted, target,
                        late_other_keys[1], pm_uid, run_late_exhausted, run_late_exhausted, target,
                    ),
                )

        await upsert_user_preferences(
            user_id=pm_uid,
            model_preference={
                "dalton_notify_enabled": True,
                "dalton_notify_targets": [target],
                "dalton_notify_routes": {"data:softbank-nav-monitor": [target]},
            },
            conn=admin_conn,
        )

        send_spy = create_autospec(ct_mod.post_data_task_gateway_notify)

        # 1. `reconcile_uncertain_data_task_deliveries` recovers `run_ready_reconcile` (`pending/NULL/3`)
        #    directly when all original-recipient items are `sent`
        #    Temporarily hide `run_ready_retry` and `run_ready_per_row` as `sent` so we test each path cleanly
        async with admin_conn.cursor() as cur:
            await cur.execute(
                "UPDATE dalton_notify_deliveries SET status = 'sent' WHERE execution_id IN (%s, %s)",
                (run_ready_retry, run_ready_per_row),
            )

        assert await dtn_db.reconcile_uncertain_data_task_deliveries(limit=10) == 1
        async with admin_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT status, attempt_count, error_code FROM dalton_notify_deliveries WHERE execution_id = %s",
                (run_ready_reconcile,),
            )
            assert await cur.fetchone() == {
                "status": "sent",
                "attempt_count": 3,
                "error_code": None,
            }
            await cur.execute(
                "SELECT notify_status FROM dalton_data_task_runs WHERE run_id = %s::uuid",
                (run_ready_reconcile,),
            )
            assert (await cur.fetchone())["notify_status"] == "dispatched"
            # `run_late_exhausted` (item 1 still `in_flight`) was NOT recovered
            await cur.execute(
                "SELECT status, attempt_count, error_code FROM dalton_notify_deliveries WHERE execution_id = %s",
                (run_late_exhausted,),
            )
            assert await cur.fetchone() == {
                "status": "pending",
                "attempt_count": 3,
                "error_code": None,
            }

        # 2. `retry_failed_notify_deliveries` recovers `run_ready_retry` (`pending/NULL/3`, items `sent`)
        #    to `sent` + `dispatched` with 0 send calls, while transitioning incomplete `run_late_exhausted`
        #    (`pending/NULL/3`, item 1 `in_flight`) to `failed/attempts_exhausted`
        async with admin_conn.cursor() as cur:
            await cur.execute(
                "UPDATE dalton_notify_deliveries SET status = 'pending', error_code = NULL WHERE execution_id = %s",
                (run_ready_retry,),
            )

        retry_rec_count = await notify_dispatch_mod.retry_failed_notify_deliveries(
            limit=10,
            max_attempts=3,
            stale_pending_minutes=10,
            data_task_notify_fn=send_spy,
        )
        assert retry_rec_count == 1
        assert send_spy.call_count == 0
        async with admin_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT status, attempt_count, error_code FROM dalton_notify_deliveries WHERE execution_id = %s",
                (run_ready_retry,),
            )
            assert await cur.fetchone() == {
                "status": "sent",
                "attempt_count": 3,
                "error_code": None,
            }
            await cur.execute(
                "SELECT notify_status FROM dalton_data_task_runs WHERE run_id = %s::uuid",
                (run_ready_retry,),
            )
            assert (await cur.fetchone())["notify_status"] == "dispatched"

            await cur.execute(
                "SELECT status, attempt_count, error_code FROM dalton_notify_deliveries WHERE execution_id = %s",
                (run_late_exhausted,),
            )
            assert await cur.fetchone() == {
                "status": "failed",
                "attempt_count": 3,
                "error_code": "attempts_exhausted",
            }
            await cur.execute(
                "SELECT notify_status FROM dalton_data_task_runs WHERE run_id = %s::uuid",
                (run_late_exhausted,),
            )
            assert (await cur.fetchone())["notify_status"] == "pending_dispatch"

        # 3. Per-row pre-exhaustion / pre-revocation check in `retry_failed_notify_deliveries`
        #    recovers `run_ready_per_row` (`pending/NULL/3`) even when task is disabled and routes removed
        async with admin_conn.cursor() as cur:
            await cur.execute(
                "UPDATE dalton_notify_deliveries SET status = 'pending', error_code = NULL WHERE execution_id = %s",
                (run_ready_per_row,),
            )
            await cur.execute(
                "UPDATE dalton_data_task_defs SET enabled = FALSE, notify_enabled = FALSE WHERE job_key = 'softbank-nav-monitor'"
            )

        async def _noop_top_reconcile(**_kw: Any) -> int:
            return 0

        per_row_count = await notify_dispatch_mod.retry_failed_notify_deliveries(
            limit=10,
            max_attempts=3,
            stale_pending_minutes=10,
            reconcile_data_tasks_fn=_noop_top_reconcile,
            data_task_notify_fn=send_spy,
        )
        assert per_row_count == 1
        assert send_spy.call_count == 0
        async with admin_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT status, attempt_count, error_code FROM dalton_notify_deliveries WHERE execution_id = %s",
                (run_ready_per_row,),
            )
            assert await cur.fetchone() == {
                "status": "sent",
                "attempt_count": 3,
                "error_code": None,
            }
            await cur.execute(
                "SELECT notify_status FROM dalton_data_task_runs WHERE run_id = %s::uuid",
                (run_ready_per_row,),
            )
            assert (await cur.fetchone())["notify_status"] == "dispatched"

        # 4. Late completion of `run_late_exhausted`'s second item (`late_orig_keys[1] -> 'sent'`)
        #    recovers the `failed/attempts_exhausted` outer row to `sent` (`error_code=None`, `attempt_count=3`)
        #    and the run to `notify_status='dispatched'` with 0 send calls!
        async with admin_conn.cursor() as cur:
            await cur.execute(
                "UPDATE dalton_channel_deliveries SET status = 'sent', sent_chunks = 1 WHERE delivery_key = %s",
                (late_orig_keys[1],),
            )

        assert await dtn_db.reconcile_uncertain_data_task_deliveries(limit=10) == 1
        assert send_spy.call_count == 0
        async with admin_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT status, attempt_count, error_code FROM dalton_notify_deliveries WHERE execution_id = %s",
                (run_late_exhausted,),
            )
            assert await cur.fetchone() == {
                "status": "sent",
                "attempt_count": 3,
                "error_code": None,
            }
            await cur.execute(
                "SELECT notify_status FROM dalton_data_task_runs WHERE run_id = %s::uuid",
                (run_late_exhausted,),
            )
            assert (await cur.fetchone())["notify_status"] == "dispatched"
    finally:
        async with admin_conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM dalton_notify_deliveries WHERE execution_id = ANY(%s)",
                (all_runs,),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_deliveries WHERE run_id = ANY(%s)",
                (all_runs,),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_identities WHERE user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM dalton_data_task_runs WHERE run_id = ANY(%s::uuid[])",
                (all_runs,),
            )
            await cur.execute(
                "DELETE FROM dalton_data_task_defs WHERE job_key = 'softbank-nav-monitor'"
            )
            await cur.execute(
                "DELETE FROM user_preferences WHERE user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM dalton_credential_holder WHERE holder_user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM users WHERE user_id = %s",
                (pm_uid,),
            )
        await admin_conn.close()



@pytest.mark.asyncio
async def test_scheduler_cancel_with_concurrent_retry_attempt_protection_db(
    migrated_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real PostgreSQL concurrency test for Stage B:
    1. `claim_target_delivery_with_attempt` atomically returns `(True, 1)` on initial claim,
       `(False, None)` on competing claim while `pending`, and `(True, 2)` on re-claim after `failed`.
    2. Using two real PostgreSQL connections and event coordination (`scheduler_cancel_with_new_retry`):
       - Scheduler claims `attempt_count=2`, writes `failed` (`error_code='synthetic_retryable'`, `expected_attempt_count=2`),
         and pauses before `_shielded_mark_failed` returns;
       - Caller cancels `scheduler_task`, and `retry_failed_notify_deliveries` claims `attempt_count=3, status='pending'`;
       - Releasing the old scheduler's failure write propagates `CancelledError` without overwriting `attempt_count=3`;
       - Releasing the retry completes the item (`sent`), updates outer delivery to `status='sent', attempt_count=3, error_code=None`,
         and updates `dalton_data_task_runs.notify_status` to `'dispatched'`.
    """
    from src.dalton.data_jobs import scheduler as sched_mod

    dsn = migrated_dsn
    pm_uid = f"pm-sched-b-{uuid4().hex[:8]}"
    open_id = f"ou_sched_b_{uuid4().hex[:8]}"
    target = f"feishu:user:{open_id}"
    canonical_target = "feishu:@me"
    claim_check_run = str(uuid4())
    race_run = str(uuid4())
    all_runs = [claim_check_run, race_run]

    path_map = build_path_map(
        host_var_dir=tmp_path / "recb_h_var",
        backend_var_dir=tmp_path / "recb_b_var",
    )
    outbox_doc = {
        "text": "Part B concurrency report",
        "items": [{"index": 0, "text": "Part B item 0"}],
    }
    for rid in all_runs:
        rdir = path_map.backend_run_artifacts_dir(rid)
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "outbox.json").write_text(json.dumps(outbox_doc), encoding="utf-8")

    @asynccontextmanager
    async def _real_db_conn(conn: Any = None):
        if conn is not None:
            yield conn
            return
        c = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
        try:
            yield c
        finally:
            await c.close()

    async def _real_get_prefs(user_id: str) -> dict[str, Any] | None:
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as c:
            async with c.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT model_preference, other_preference FROM user_preferences WHERE user_id = %s",
                    (user_id,),
                )
                return await cur.fetchone()

    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    for mod in (dtn_db, cg_db, notify_dispatch_mod, roles_mod):
        monkeypatch.setattr(
            mod,
            "get_db_connection",
            create_autospec(mod.get_db_connection, side_effect=_real_db_conn),
        )
    monkeypatch.setattr(
        dtn_db,
        "build_path_map",
        create_autospec(dtn_db.build_path_map, return_value=path_map),
    )
    monkeypatch.setattr(
        model_prefs_mod,
        "get_user_preferences",
        create_autospec(model_prefs_mod.get_user_preferences, side_effect=_real_get_prefs),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "get_user_tier",
        create_autospec(access_tiers_mod.get_user_tier, return_value="admin"),
    )

    admin_conn = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
    first_failed_written = asyncio.Event()
    release_failed_write = asyncio.Event()
    retry_entered = asyncio.Event()
    release_retry = asyncio.Event()
    owned_tasks: list[asyncio.Task[Any]] = []
    try:
        manifest = load_data_task_manifest()
        slot_base = datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc)
        race_item_key = dtn_db.build_data_task_item_delivery_key(
            run_id=race_run,
            platform="feishu",
            recipient_id=open_id,
            item_index=0,
        )
        race_meta = dtn_db.build_reconcile_identity_metadata(
            platform="feishu",
            recipient_id=open_id,
            canonical_target_address=canonical_target,
            delivery_keys=[race_item_key],
        )
        async with admin_conn.transaction():
            await sync_manifest_to_db(admin_conn, manifest)
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_data_task_defs
                    SET enabled = TRUE, notify_enabled = TRUE
                    WHERE job_key = 'softbank-nav-monitor'
                    """
                )
                await cur.execute(
                    """
                    INSERT INTO users (user_id, email, name, created_at, updated_at)
                    VALUES (%s, %s, %s, NOW(), NOW())
                    ON CONFLICT (user_id) DO NOTHING
                    """,
                    (pm_uid, f"{pm_uid}@synth.local", pm_uid),
                )
                await _seed_admin_role(cur, pm_uid)
                await cur.execute(
                    """
                    INSERT INTO dalton_channel_identities (user_id, platform, platform_user_id)
                    VALUES (%s, 'feishu', %s)
                    """,
                    (pm_uid, open_id),
                )
                for idx, rid in enumerate(all_runs):
                    s_utc = slot_base + timedelta(minutes=idx * 5)
                    await cur.execute(
                        """
                        INSERT INTO dalton_data_task_runs (
                            run_id, job_key, generation, trigger_source,
                            scheduled_slot_utc, deadline_utc, status,
                            outbox_payload, notify_status
                        )
                        VALUES (%s::uuid, 'softbank-nav-monitor', 1, 'cron', %s, %s, 'succeeded', %s, 'pending_dispatch')
                        """,
                        (rid, s_utc, s_utc + timedelta(minutes=10), Jsonb(outbox_doc)),
                    )
                await cur.execute(
                    """
                    INSERT INTO dalton_notify_deliveries (
                        delivery_id, execution_id, automation_id, user_id,
                        channel, target, status, attempt_count, error_code,
                        payload_json, created_at, updated_at
                    )
                    VALUES (
                        %s, %s, 'data:softbank-nav-monitor', %s,
                        'feishu', %s, 'failed', 1, 'synthetic_retryable',
                        %s, NOW() - INTERVAL '25 minutes', NOW() - INTERVAL '25 minutes'
                    )
                    """,
                    (
                        str(uuid4()),
                        race_run,
                        pm_uid,
                        target,
                        Jsonb({"route_key": "data:softbank-nav-monitor", "text": "Part B", **race_meta}),
                    ),
                )

        await upsert_user_preferences(
            user_id=pm_uid,
            model_preference={
                "dalton_notify_enabled": True,
                "dalton_notify_targets": [target],
                "dalton_notify_routes": {"data:softbank-nav-monitor": [target]},
            },
            conn=admin_conn,
        )

        # 1. Verify atomic claim attempt_count against real PostgreSQL
        assert (
            await notify_dispatch_mod.claim_target_delivery_with_attempt(
                claim_check_run,
                "feishu",
                target,
                user_id=pm_uid,
                automation_id="data:softbank-nav-monitor",
                payload={"route_key": "data:softbank-nav-monitor"},
            )
            == (True, 1)
        )
        assert (
            await notify_dispatch_mod.claim_target_delivery_with_attempt(
                claim_check_run,
                "feishu",
                target,
                user_id=pm_uid,
                automation_id="data:softbank-nav-monitor",
                payload={"route_key": "data:softbank-nav-monitor"},
            )
            == (False, None)
        )
        assert (
            await notify_dispatch_mod.claim_target_delivery(
                claim_check_run,
                "feishu",
                target,
                user_id=pm_uid,
                automation_id="data:softbank-nav-monitor",
                payload={"route_key": "data:softbank-nav-monitor"},
            )
            is False
        )
        assert (
            await notify_dispatch_mod.mark_target_delivery(
                claim_check_run,
                "feishu",
                target,
                status="failed",
                error_code="ReadTimeout",
                expected_status="pending",
                expected_attempt_count=1,
            )
            is True
        )
        assert (
            await notify_dispatch_mod.claim_target_delivery_with_attempt(
                claim_check_run,
                "feishu",
                target,
                user_id=pm_uid,
                automation_id="data:softbank-nav-monitor",
                payload={"route_key": "data:softbank-nav-monitor"},
            )
            == (True, 2)
        )
        assert (
            await notify_dispatch_mod.mark_target_delivery(
                claim_check_run,
                "feishu",
                target,
                status="sent",
                error_code=None,
                expected_status="pending",
                expected_attempt_count=2,
            )
            is True
        )

        # 2. Event-controlled concurrency race (`scheduler_cancel_with_new_retry`)
        real_mark = notify_dispatch_mod.mark_target_delivery
        real_claim = notify_dispatch_mod.claim_target_delivery
        mark_calls: list[dict[str, Any]] = []

        async def _read_race_state() -> dict[str, Any]:
            async with admin_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT attempt_count, status, error_code FROM dalton_notify_deliveries WHERE execution_id = %s",
                    (race_run,),
                )
                outer = await cur.fetchone()
                await cur.execute(
                    "SELECT notify_status FROM dalton_data_task_runs WHERE run_id = %s::uuid",
                    (race_run,),
                )
                run_row = await cur.fetchone()
                return {
                    "outer": dict(outer) if outer else None,
                    "run_notify_status": run_row["notify_status"] if run_row else None,
                }

        async def _coordinated_mark(*args: Any, **kwargs: Any) -> bool:
            res = await real_mark(*args, **kwargs)
            mark_calls.append(
                {
                    "status": kwargs.get("status"),
                    "error_code": kwargs.get("error_code"),
                    "expected_attempt_count": kwargs.get("expected_attempt_count"),
                    "updated": res,
                }
            )
            if kwargs.get("status") == "failed" and not first_failed_written.is_set():
                first_failed_written.set()
                await release_failed_write.wait()
            return res

        async def _claim_through_real(*args: Any, **kwargs: Any) -> Any:
            return await real_claim(*args, **kwargs)

        async def _synthetic_failure(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return {
                "ok": False,
                "status": "failed",
                "results": [
                    {
                        "target": target,
                        "ok": False,
                        "status": "failed",
                        "error_code": "synthetic_retryable",
                    }
                ],
            }

        async def _synthetic_retry(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            retry_entered.set()
            await release_retry.wait()
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO dalton_channel_deliveries (
                        delivery_key, kind, user_id, run_id, execution_id,
                        is_current, has_non_empty_text, platform, target_address,
                        status, total_chunks, sent_chunks, created_at, updated_at
                    )
                    VALUES (%s, 'data_task', %s, %s, %s::uuid, TRUE, TRUE, 'feishu', %s, 'sent', 1, 1, NOW(), NOW())
                    ON CONFLICT (delivery_key) DO UPDATE
                    SET status = 'sent', sent_chunks = 1, updated_at = NOW()
                    """,
                    (race_item_key, pm_uid, race_run, race_run, canonical_target),
                )
            return {
                "ok": True,
                "results": [{"target": target, "ok": True, "status": "sent"}],
            }

        sched_conn = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
        lock_conn = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
        try:
            assert await sched_mod.try_scheduler_lock(lock_conn) is True
            scheduler_task = asyncio.create_task(
                sched_mod.dispatch_data_task_run_notification(
                    sched_conn,
                    lock_conn=lock_conn,
                    run_id=race_run,
                    job_key="softbank-nav-monitor",
                    db_outbox_payload=outbox_doc,
                    path_map=path_map,
                    evaluate_eligibility_fn=create_autospec(
                        notify_dispatch_mod.evaluate_user_notify_eligibility,
                        return_value=(True, None, [target]),
                    ),
                    claim_target_fn=create_autospec(
                        real_claim, side_effect=_claim_through_real
                    ),
                    post_notify_fn=create_autospec(
                        ct_mod.post_data_task_gateway_notify,
                        side_effect=_synthetic_failure,
                    ),
                    mark_target_fn=create_autospec(
                        real_mark, side_effect=_coordinated_mark
                    ),
                    fetch_deliveries_fn=create_autospec(
                        notify_dispatch_mod.fetch_execution_deliveries,
                        side_effect=notify_dispatch_mod.fetch_execution_deliveries,
                    ),
                )
            )
            owned_tasks.append(scheduler_task)
            await asyncio.wait_for(first_failed_written.wait(), timeout=5.0)
            assert await _read_race_state() == {
                "outer": {
                    "attempt_count": 2,
                    "status": "failed",
                    "error_code": "synthetic_retryable",
                },
                "run_notify_status": "pending_dispatch",
            }

            scheduler_task.cancel()
            await asyncio.sleep(0)

            retry_task = asyncio.create_task(
                notify_dispatch_mod.retry_failed_notify_deliveries(
                    limit=10,
                    max_attempts=3,
                    stale_pending_minutes=10,
                    data_task_notify_fn=create_autospec(
                        ct_mod.post_data_task_gateway_notify,
                        side_effect=_synthetic_retry,
                    ),
                )
            )
            owned_tasks.append(retry_task)
            retry_started = asyncio.create_task(retry_entered.wait())
            owned_tasks.append(retry_started)
            await asyncio.wait(
                [retry_task, retry_started], timeout=5.0,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if retry_task.done():
                await retry_task
            assert retry_entered.is_set(), await _read_race_state()
            assert await _read_race_state() == {
                "outer": {
                    "attempt_count": 3,
                    "status": "pending",
                    "error_code": None,
                },
                "run_notify_status": "pending_dispatch",
            }

            release_failed_write.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(scheduler_task, timeout=5.0)

            # After old scheduler cancellation cleanup, the new retry's attempt_count=3 is untouched!
            assert await _read_race_state() == {
                "outer": {
                    "attempt_count": 3,
                    "status": "pending",
                    "error_code": None,
                },
                "run_notify_status": "pending_dispatch",
            }
            assert mark_calls == [
                {
                    "status": "failed",
                    "error_code": "synthetic_retryable",
                    "expected_attempt_count": 2,
                    "updated": True,
                }
            ]

            release_retry.set()
            retry_sent_count = await asyncio.wait_for(retry_task, timeout=5.0)
            assert retry_sent_count == 1
            status = await sched_mod.dispatch_data_task_run_notification(
                sched_conn,
                lock_conn=lock_conn,
                run_id=race_run,
                job_key="softbank-nav-monitor",
                db_outbox_payload=outbox_doc,
                path_map=path_map,
                evaluate_eligibility_fn=create_autospec(
                    notify_dispatch_mod.evaluate_user_notify_eligibility,
                    return_value=(True, None, [target]),
                ),
            )
            assert status == "dispatched"
            assert await _read_race_state() == {
                "outer": {
                    "attempt_count": 3,
                    "status": "sent",
                    "error_code": None,
                },
                "run_notify_status": "dispatched",
            }
            await sched_mod.release_scheduler_lock(lock_conn, close_conn=False)
        finally:
            await sched_conn.close()
            await lock_conn.close()
    finally:
        release_failed_write.set()
        release_retry.set()
        for t in owned_tasks:
            if not t.done():
                t.cancel()
        async with admin_conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM dalton_notify_deliveries WHERE execution_id = ANY(%s)",
                (all_runs,),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_deliveries WHERE run_id = ANY(%s)",
                (all_runs,),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_identities WHERE user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM dalton_data_task_runs WHERE run_id = ANY(%s::uuid[])",
                (all_runs,),
            )
            await cur.execute(
                "DELETE FROM dalton_data_task_defs WHERE job_key = 'softbank-nav-monitor'"
            )
            await cur.execute(
                "DELETE FROM user_preferences WHERE user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM dalton_credential_holder WHERE holder_user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM users WHERE user_id = %s",
                (pm_uid,),
            )
        await admin_conn.close()


@pytest.mark.asyncio
async def test_retry_connect_budget_and_unstarted_claim_release_db(
    migrated_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real PostgreSQL verification for Stage C:
    1. Remaining budget exhausted during eligibility resolution (`29.95s / 30.0s`):
       row is not claimed, transport is not called, `status='failed'` and `attempt_count` stay unchanged.
    2. Remaining budget exhausted during DB claim (including on 3rd attempt `attempt_count: 2 -> 3`):
       transport is not called, row is restored to `status='failed', attempt_count=2` (not left `uncertain` or `attempts_exhausted`),
       and `_release_unstarted_retry_claim` with `claimed_attempt_count=2` never overwrites a concurrent `attempt_count=3`.
    3. Real `post_data_task_gateway_notify` + synthetic `ConnectTimeout`:
       receives remaining `timeout_s` budget, completes `ConnectTimeout` classification without 0.1s preemption,
       and persists retryable `status='failed', error_code='ConnectTimeout'` with `dalton_channel_deliveries` count 0.
    4. Real `post_data_task_gateway_notify` + synthetic `ReadTimeout`:
       persists `status='pending', error_code='delivery_uncertain'` and is not auto-resent on subsequent retry scan.
    """
    import time

    dsn = migrated_dsn
    pm_uid = f"pm-stage-c-{uuid4().hex[:8]}"
    run_id = str(uuid4())
    all_runs = [run_id]
    open_id = "ou_" + uuid4().hex
    target = f"feishu:user:{open_id}"

    path_map = build_path_map(
        host_var_dir=tmp_path / "stage_c_h_var",
        backend_var_dir=tmp_path / "stage_c_b_var",
    )

    @asynccontextmanager
    async def _real_db_conn(conn: Any = None):
        if conn is not None:
            yield conn
            return
        c = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
        try:
            yield c
        finally:
            await c.close()

    async def _real_get_prefs(user_id: str) -> dict[str, Any] | None:
        async with await psycopg.AsyncConnection.connect(
            dsn, autocommit=True
        ) as c:
            async with c.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT model_preference, other_preference FROM user_preferences WHERE user_id = %s",
                    (user_id,),
                )
                return await cur.fetchone()

    monkeypatch.setenv("CHANNEL_GATEWAY_URL", "http://synthetic.invalid")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setattr(
        dtn_db,
        "build_path_map",
        create_autospec(dtn_db.build_path_map, return_value=path_map),
    )
    for mod in (dtn_db, cg_db, notify_dispatch_mod, roles_mod):
        monkeypatch.setattr(
            mod,
            "get_db_connection",
            create_autospec(mod.get_db_connection, side_effect=_real_db_conn),
        )
    monkeypatch.setattr(
        model_prefs_mod,
        "get_user_preferences",
        create_autospec(
            model_prefs_mod.get_user_preferences, side_effect=_real_get_prefs
        ),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "get_user_tier",
        create_autospec(access_tiers_mod.get_user_tier, return_value="admin"),
    )

    from types import SimpleNamespace

    base_mono = time.monotonic()
    clock = {"elapsed": 0.0}
    monkeypatch.setattr(
        notify_dispatch_mod,
        "time",
        SimpleNamespace(monotonic=lambda: base_mono + clock["elapsed"]),
    )

    admin_conn = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
    try:
        manifest = load_data_task_manifest()
        slot_utc = datetime(2026, 11, 10, 14, 0, tzinfo=timezone.utc)
        outbox_doc = {"items": [{"index": 0, "text": "Stage C diagnostic item"}]}
        async with admin_conn.transaction():
            await sync_manifest_to_db(admin_conn, manifest)
            async with admin_conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_data_task_defs
                    SET enabled = TRUE, notify_enabled = TRUE
                    WHERE job_key = 'softbank-nav-monitor'
                    """
                )
                await cur.execute(
                    """
                    INSERT INTO users (user_id, email, name, created_at, updated_at)
                    VALUES (%s, %s, %s, NOW(), NOW())
                    ON CONFLICT (user_id) DO NOTHING
                    """,
                    (pm_uid, f"{pm_uid}@synth.local", pm_uid),
                )
                await _seed_admin_role(cur, pm_uid)
                await cur.execute(
                    """
                    INSERT INTO user_preferences (user_id, model_preference, other_preference, created_at, updated_at)
                    VALUES (%s, %s::jsonb, '{}'::jsonb, NOW(), NOW())
                    """,
                    (
                        pm_uid,
                        json.dumps(
                            {
                                "dalton_notify_enabled": True,
                                "dalton_notify_targets": [target],
                                "dalton_notify_routes": {
                                    "data:softbank-nav-monitor": [target]
                                },
                            }
                        ),
                    ),
                )
                await cur.execute(
                    """
                    INSERT INTO dalton_channel_identities (user_id, platform, platform_user_id)
                    VALUES (%s, 'feishu', %s)
                    """,
                    (pm_uid, open_id),
                )
                await cur.execute(
                    """
                    INSERT INTO dalton_data_task_runs (
                        run_id, job_key, trigger_source, scheduled_slot_utc,
                        deadline_utc, status, notify_status, outbox_payload
                    )
                    VALUES (%s::uuid, 'softbank-nav-monitor', 'cron', %s, %s, 'succeeded', 'pending_dispatch', %s::jsonb)
                    """,
                    (
                        run_id,
                        slot_utc,
                        slot_utc + timedelta(minutes=10),
                        json.dumps(outbox_doc),
                    ),
                )
                await cur.execute(
                    """
                    INSERT INTO dalton_notify_deliveries (
                        delivery_id, execution_id, automation_id, user_id, channel, target,
                        status, error_code, attempt_count, payload_json, created_at, updated_at
                    )
                    VALUES (%s::uuid, %s, 'data:softbank-nav-monitor', %s, 'feishu', %s, 'failed', 'ConnectError', 1, %s::jsonb, NOW(), NOW())
                    """,
                    (
                        str(uuid4()),
                        run_id,
                        pm_uid,
                        target,
                        json.dumps(
                            {
                                "route_key": "data:softbank-nav-monitor",
                                "job_key": "softbank-nav-monitor",
                                "run_id": run_id,
                                "expected_item_count": 1,
                            }
                        ),
                    ),
                )

        async def _read_outer() -> dict[str, Any]:
            async with admin_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT status, error_code, attempt_count
                    FROM dalton_notify_deliveries
                    WHERE execution_id = %s AND channel = 'feishu' AND target = %s
                    """,
                    (run_id, target),
                )
                row = await cur.fetchone()
                await cur.execute(
                    "SELECT COUNT(*) AS cnt FROM dalton_channel_deliveries WHERE run_id = %s",
                    (run_id,),
                )
                cnt = (await cur.fetchone())["cnt"]
                return {"outer": dict(row) if row else None, "item_count": cnt}

        # ---------------------------------------------------------------------
        # 1. Remaining budget exhausted during eligibility (`29.95s / 30.0s`):
        #    No claim, no transport call, `attempt_count=1` and `status='failed'` preserved.
        # ---------------------------------------------------------------------
        clock["elapsed"] = 0.0
        connect_record: dict[str, Any] = {
            "started": False,
            "cancelled": False,
            "timeout": None,
        }

        class _SlowConnectTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(
                self, request: httpx.Request
            ) -> httpx.Response:
                connect_record["started"] = True
                connect_record["timeout"] = dict(
                    request.extensions.get("timeout") or {}
                )
                try:
                    await asyncio.sleep(0.25)
                except asyncio.CancelledError:
                    connect_record["cancelled"] = True
                    raise
                raise httpx.ConnectTimeout("connect timed out", request=request)

        orig_build_ephemeral_client = ct_mod._build_ephemeral_client

        monkeypatch.setattr(
            ct_mod,
            "_build_ephemeral_client",
            create_autospec(
                orig_build_ephemeral_client,
                side_effect=lambda: httpx.AsyncClient(
                    transport=_SlowConnectTransport()
                ),
            ),
        )

        async def _routes_exhausting_budget(_uid: str | None) -> dict[str, list[str]]:
            clock["elapsed"] = 249.95
            return {"data:softbank-nav-monitor": [target]}

        sent_1 = await notify_dispatch_mod.retry_failed_notify_deliveries(
            data_task_notify_fn=ct_mod.post_data_task_gateway_notify,
            resolve_enabled_fn=create_autospec(
                notify_dispatch_mod.resolve_dalton_notify_enabled,
                return_value=True,
            ),
            resolve_overrides_fn=create_autospec(
                notify_dispatch_mod.resolve_dalton_notify_overrides,
                return_value={},
            ),
            resolve_targets_fn=create_autospec(
                notify_dispatch_mod.resolve_dalton_notify_targets,
                return_value=[target],
            ),
            resolve_routes_fn=create_autospec(
                notify_dispatch_mod.resolve_dalton_notify_routes,
                side_effect=_routes_exhausting_budget,
            ),
            is_admin_fn=create_autospec(
                notify_dispatch_mod.resolve_dalton_notify_enabled,
                return_value=True,
            ),
            max_duration_s=250.0,
        )
        assert sent_1 == 0
        assert connect_record["started"] is False
        assert connect_record["cancelled"] is False
        assert await _read_outer() == {
            "outer": {
                "status": "failed",
                "error_code": "ConnectError",
                "attempt_count": 1,
            },
            "item_count": 0,
        }

        # ---------------------------------------------------------------------
        # 2. Post-claim release on attempt 3 (`attempt_count = 2 -> 3`) and concurrent attempt protection:
        # ---------------------------------------------------------------------
        async with admin_conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE dalton_notify_deliveries
                SET status = 'pending', error_code = NULL, attempt_count = 3, updated_at = NOW()
                WHERE execution_id = %s AND channel = 'feishu' AND target = %s
                """,
                (run_id, target),
            )
        released_att3 = await notify_dispatch_mod._release_unstarted_retry_claim(
            run_id,
            "feishu",
            target,
            claimed_attempt_count=3,
            restored_error_code="ConnectError",
        )
        assert released_att3 is True
        assert await _read_outer() == {
            "outer": {
                "status": "failed",
                "error_code": "ConnectError",
                "attempt_count": 2,
            },
            "item_count": 0,
        }

        # Simulate concurrent worker advancing row to `status='pending', attempt_count=3`:
        # releasing stale `claimed_attempt_count=2` must NOT overwrite `attempt_count=3`!
        async with admin_conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE dalton_notify_deliveries
                SET status = 'pending', error_code = NULL, attempt_count = 3, updated_at = NOW()
                WHERE execution_id = %s AND channel = 'feishu' AND target = %s
                """,
                (run_id, target),
            )
        released_stale = await notify_dispatch_mod._release_unstarted_retry_claim(
            run_id,
            "feishu",
            target,
            claimed_attempt_count=2,
            restored_error_code="ConnectError",
        )
        assert released_stale is False
        assert await _read_outer() == {
            "outer": {
                "status": "pending",
                "error_code": None,
                "attempt_count": 3,
            },
            "item_count": 0,
        }

        # A released attempt belongs to the worker that subsequently claims it.
        await admin_conn.execute(
            "UPDATE dalton_notify_deliveries SET status='failed', error_code='ConnectError', attempt_count=2 WHERE execution_id=%s",
            (run_id,),
        )
        released_evt = asyncio.Event()
        hold_release_evt = asyncio.Event()
        original_release = notify_dispatch_mod._release_unstarted_retry_claim

        async def _release_then_wait(*args: Any, **kwargs: Any) -> bool:
            released = await original_release(*args, **kwargs)
            assert released is True
            released_evt.set()
            await hold_release_evt.wait()
            return released

        clock["elapsed"] = 0.0
        with monkeypatch.context() as cancel_patch:
            # Gateway retry checks _remaining_retry_wall_budget_s against
            # RETRY_GATEWAY_MIN_REMAINING_BUDGET_S (244.0s): 3 pre-claim reads
            # (request_budget + outer wall check + inner wall check) pass, then
            # post-claim reads drop below floor and trigger _release_unstarted_retry_claim.
            cancel_patch.setattr(
                notify_dispatch_mod,
                "_remaining_retry_wall_budget_s",
                create_autospec(
                    notify_dispatch_mod._remaining_retry_wall_budget_s,
                    side_effect=[250.0, 250.0, 250.0, 0.1, 0.1],
                ),
            )
            cancel_patch.setattr(
                notify_dispatch_mod,
                "_release_unstarted_retry_claim",
                create_autospec(original_release, side_effect=_release_then_wait),
            )
            old_worker = asyncio.create_task(
                notify_dispatch_mod.retry_failed_notify_deliveries(
                    resolve_enabled_fn=create_autospec(notify_dispatch_mod.resolve_dalton_notify_enabled, return_value=True),
                    resolve_overrides_fn=create_autospec(notify_dispatch_mod.resolve_dalton_notify_overrides, return_value={}),
                    resolve_targets_fn=create_autospec(notify_dispatch_mod.resolve_dalton_notify_targets, return_value=[target]),
                    resolve_routes_fn=create_autospec(notify_dispatch_mod.resolve_dalton_notify_routes, return_value={"data:softbank-nav-monitor": [target]}),
                    is_admin_fn=create_autospec(notify_dispatch_mod.resolve_dalton_notify_enabled, return_value=True),
                    max_duration_s=250.0,
                )
            )
            release_wait = asyncio.create_task(released_evt.wait())
            try:
                done, _ = await asyncio.wait({old_worker, release_wait}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
                if old_worker in done:
                    await old_worker
                    pytest.fail("Worker ended before releasing its unstarted attempt")
                assert release_wait in done
                async with _real_db_conn() as next_conn:
                    async with next_conn.cursor(row_factory=dict_row) as cur:
                        await cur.execute(
                            "UPDATE dalton_notify_deliveries SET status='pending', error_code=NULL, attempt_count=attempt_count+1 WHERE execution_id=%s AND status='failed' AND attempt_count=2 RETURNING attempt_count",
                            (run_id,),
                        )
                        assert await cur.fetchone() == {"attempt_count": 3}
                old_worker.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(old_worker, timeout=5)
                assert await _read_outer() == {
                    "outer": {"status": "pending", "error_code": None, "attempt_count": 3},
                    "item_count": 0,
                }
                await notify_dispatch_mod.mark_target_delivery(
                    run_id, "feishu", target, status="sent", error_code=None,
                    expected_status="pending", expected_attempt_count=3,
                )
                assert (await _read_outer())["outer"] == {
                    "status": "sent", "error_code": None, "attempt_count": 3,
                }
            finally:
                hold_release_evt.set()
                for owned in (old_worker, release_wait):
                    if not owned.done():
                        owned.cancel()
                await asyncio.gather(old_worker, release_wait, return_exceptions=True)

        # Reset row to `status='failed', attempt_count=1` for ConnectTimeout & ReadTimeout checks
        async with admin_conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE dalton_notify_deliveries
                SET status = 'failed', error_code = 'ConnectError', attempt_count = 1, updated_at = NOW()
                WHERE execution_id = %s AND channel = 'feishu' AND target = %s
                """,
                (run_id, target),
            )

        # ---------------------------------------------------------------------
        # 3. Real `post_data_task_gateway_notify` + synthetic `ConnectTimeout`:
        #    When 5.0s elapsed out of 250.0s (245.0s remaining >= 244.0s gateway floor),
        #    read/write/pool timeout is 241.5s (>= GATEWAY_DELIVERY_READ_TIMEOUT_S = 240s)
        #    with connect=5.0s, `ConnectTimeout` is classified without cancellation, and
        #    outer row stays `failed/ConnectTimeout`.
        # ---------------------------------------------------------------------
        clock["elapsed"] = 0.0

        async def _routes_leaving_245s(_uid: str | None) -> dict[str, list[str]]:
            clock["elapsed"] = 5.0
            return {"data:softbank-nav-monitor": [target]}

        sent_3 = await notify_dispatch_mod.retry_failed_notify_deliveries(
            data_task_notify_fn=ct_mod.post_data_task_gateway_notify,
            resolve_enabled_fn=create_autospec(
                notify_dispatch_mod.resolve_dalton_notify_enabled,
                return_value=True,
            ),
            resolve_overrides_fn=create_autospec(
                notify_dispatch_mod.resolve_dalton_notify_overrides,
                return_value={},
            ),
            resolve_targets_fn=create_autospec(
                notify_dispatch_mod.resolve_dalton_notify_targets,
                return_value=[target],
            ),
            resolve_routes_fn=create_autospec(
                notify_dispatch_mod.resolve_dalton_notify_routes,
                side_effect=_routes_leaving_245s,
            ),
            is_admin_fn=create_autospec(
                notify_dispatch_mod.resolve_dalton_notify_enabled,
                return_value=True,
            ),
            max_duration_s=250.0,
        )
        assert sent_3 == 0
        assert connect_record["started"] is True
        assert connect_record["cancelled"] is False
        assert connect_record["timeout"] == {
            "connect": pytest.approx(5.0),
            "read": pytest.approx(241.5),
            "write": pytest.approx(241.5),
            "pool": pytest.approx(241.5),
        }
        assert connect_record["timeout"]["read"] >= ct_mod.GATEWAY_DELIVERY_READ_TIMEOUT_S
        assert await _read_outer() == {
            "outer": {
                "status": "failed",
                "error_code": "ConnectTimeout",
                "attempt_count": 2,
            },
            "item_count": 0,
        }

        # ---------------------------------------------------------------------
        # 4. Real `post_data_task_gateway_notify` + synthetic `ReadTimeout`:
        #    Persists `status='pending', error_code='delivery_uncertain', attempt_count=3`
        #    and is excluded from subsequent retry send attempts.
        # ---------------------------------------------------------------------
        clock["elapsed"] = 0.0
        read_timeout_calls = {"count": 0}

        class _ReadTimeoutTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(
                self, request: httpx.Request
            ) -> httpx.Response:
                read_timeout_calls["count"] += 1
                raise httpx.ReadTimeout("read timed out", request=request)

        monkeypatch.setattr(
            ct_mod,
            "_build_ephemeral_client",
            create_autospec(
                orig_build_ephemeral_client,
                side_effect=lambda: httpx.AsyncClient(
                    transport=_ReadTimeoutTransport()
                ),
            ),
        )

        sent_4 = await notify_dispatch_mod.retry_failed_notify_deliveries(
            data_task_notify_fn=ct_mod.post_data_task_gateway_notify,
            resolve_enabled_fn=create_autospec(
                notify_dispatch_mod.resolve_dalton_notify_enabled,
                return_value=True,
            ),
            resolve_overrides_fn=create_autospec(
                notify_dispatch_mod.resolve_dalton_notify_overrides,
                return_value={},
            ),
            resolve_targets_fn=create_autospec(
                notify_dispatch_mod.resolve_dalton_notify_targets,
                return_value=[target],
            ),
            resolve_routes_fn=create_autospec(
                notify_dispatch_mod.resolve_dalton_notify_routes,
                return_value={"data:softbank-nav-monitor": [target]},
            ),
            is_admin_fn=create_autospec(
                notify_dispatch_mod.resolve_dalton_notify_enabled,
                return_value=True,
            ),
            max_duration_s=250.0,
        )
        assert sent_4 == 0
        assert read_timeout_calls["count"] == 1
        assert await _read_outer() == {
            "outer": {
                "status": "pending",
                "error_code": "delivery_uncertain",
                "attempt_count": 3,
            },
            "item_count": 0,
        }

        # Next retry scan must not auto-resend uncertain row
        sent_4_again = await notify_dispatch_mod.retry_failed_notify_deliveries(
            data_task_notify_fn=ct_mod.post_data_task_gateway_notify,
            resolve_enabled_fn=create_autospec(
                notify_dispatch_mod.resolve_dalton_notify_enabled,
                return_value=True,
            ),
            resolve_overrides_fn=create_autospec(
                notify_dispatch_mod.resolve_dalton_notify_overrides,
                return_value={},
            ),
            resolve_targets_fn=create_autospec(
                notify_dispatch_mod.resolve_dalton_notify_targets,
                return_value=[target],
            ),
            resolve_routes_fn=create_autospec(
                notify_dispatch_mod.resolve_dalton_notify_routes,
                return_value={"data:softbank-nav-monitor": [target]},
            ),
            is_admin_fn=create_autospec(
                notify_dispatch_mod.resolve_dalton_notify_enabled,
                return_value=True,
            ),
            max_duration_s=250.0,
        )
        assert sent_4_again == 0
        assert read_timeout_calls["count"] == 1
    finally:
        async with admin_conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM dalton_notify_deliveries WHERE execution_id = ANY(%s)",
                (all_runs,),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_deliveries WHERE run_id = ANY(%s)",
                (all_runs,),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_identities WHERE user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM dalton_data_task_runs WHERE run_id = ANY(%s::uuid[])",
                (all_runs,),
            )
            await cur.execute(
                "DELETE FROM dalton_data_task_defs WHERE job_key = 'softbank-nav-monitor'"
            )
            await cur.execute(
                "DELETE FROM user_preferences WHERE user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM dalton_credential_holder WHERE holder_user_id = %s",
                (pm_uid,),
            )
            await cur.execute(
                "DELETE FROM users WHERE user_id = %s",
                (pm_uid,),
            )
        await admin_conn.close()


